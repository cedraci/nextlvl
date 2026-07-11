# Phase 3: Email Enquiry Agent — Design Spec

**Date:** 2026-07-11
**Status:** Approved for implementation planning

## Context

This is Phase 3 of the `nextlvl` initiative. Phase 1 (data foundation) built a
PostgreSQL database of custodian holdings data. Phase 2 (content indexing)
built a searchable hybrid vector + full-text index of company Outlook
mailboxes and SharePoint files, entirely self-hosted (Ollama for embeddings,
pgvector + PostgreSQL full-text search — no paid AI/search subscription).

This phase adds the first AI agent: when an employee flags a client enquiry
email, the agent retrieves relevant holdings data and indexed content, drafts
a reply using a self-hosted LLM, and creates that reply as an Outlook draft
for the employee to review and send. **The agent never sends an email
itself** — this was established as a hard requirement from the start of the
project and remains unchanged here.

## Scope decisions (from brainstorming)

- **Generation model:** the cost-conscious, self-hosted-only philosophy from
  Phase 2 extends to drafting, not just embeddings. No paid API calls
  anywhere in this phase. Drafting runs on the same GPU server as Phase 2's
  Ollama embeddings, on a larger model sized for the confirmed 40GB+ VRAM
  (see Model choice below).
- **Mailbox scope:** every employee mailbox is watched, not a single shared
  enquiry address, since clients may email their relationship manager
  directly.
- **Enquiry detection:** employees manually flag which emails need a drafted
  reply, by applying an Outlook category (e.g. `Draft-Reply`) to the message
  in their own mailbox. No automatic classification of "is this a client
  enquiry" — this keeps false positives at zero and requires no tuning.
- **Detection cadence:** hourly poll, matching Phase 2's content-sync
  cadence. Not real-time/webhook-driven — draft turnaround within the hour is
  acceptable, and this avoids standing up a webhook receiver.
- **Client identification:** the enquiry's sender email address is matched
  against `Client.email` (already present in Phase 1's schema). If no match
  is found, the agent still drafts a reply, but includes an explicit note
  asking the employee to confirm which client this is — it does not guess.
- **Data sources for retrieval:** both Phase 1's structured holdings data and
  Phase 2's content index are used for every enquiry, unconditionally (see
  Architecture below) — most real client questions blend "what's my balance"
  with "what were the terms of my mandate," and this phase handles both from
  the start.
- **Access control:** content search is NOT restricted to what the flagging
  employee could otherwise access — the whole index is searched regardless
  of who flagged the enquiry. This mirrors Phase 2's explicit deferral of
  query-time ACL enforcement. The safety backstop is that every draft is
  human-reviewed before anything is sent; proper ACL enforcement should be
  addressed before any wider, less-supervised rollout.
- **Retrieval orchestration:** every enquiry always retrieves both holdings
  data and content-index search results — there is no classification step
  and no agentic tool-calling loop deciding what to fetch. This is the
  simplest of the approaches considered (see Architecture) and was chosen
  deliberately over a more flexible tool-calling agent, since the added
  flexibility wasn't judged worth the extra complexity for this phase.
- **Draft delivery:** the agent creates a real Outlook draft reply,
  pre-addressed and correctly threaded to the original message, in the
  employee's own mailbox. The employee reviews and sends it themselves,
  directly in Outlook — no new tool for employees to learn.
- **Audit trail:** every enquiry gets a full audit record — what was
  retrieved (the exact holdings values shown, the exact content chunks
  used), the exact draft text produced, and (via a later follow-up check)
  whether it was eventually sent, edited-then-sent, or discarded. This is a
  regulated asset management company; compliance and the ability to review
  what the agent did are treated as first-class requirements, not an
  afterthought.

## Model choice

The confirmed GPU (40GB+ VRAM — A100/H100/multi-GPU class) comfortably fits
a 70B-class open-weight model at a reasonable quantization, which is a
meaningful step up in writing/reasoning quality from smaller models.

**Recommended: Llama 3.3 70B Instruct** (`llama3.3:70b` in Ollama). Strong
general instruction-following and writing quality among open-weight models,
128K context window (comfortably fits holdings data plus several retrieved
content chunks), and well-supported in Ollama.

**Alternative: Qwen2.5 72B Instruct** — comparable overall quality, and
sometimes stronger on structured/numeric content, which is relevant given
holdings figures are part of every draft's input. Also well-supported in
Ollama.

Either is a reasonable starting point; the final choice should be validated
empirically during implementation by comparing actual draft quality on
representative sample enquiries, since writing-quality comparisons are only
partially predicted by benchmarks. This is a runtime configuration choice
(model name passed to the existing `OllamaEmbedder`-adjacent drafting
client), not an architectural one — switching models later requires no code
change.

## Architecture & components

Extends Phase 1/2's pattern (scheduled Python script, Graph API client with
retry/backoff, ops alerting on failure, per-item failure isolation) with:

1. **Enquiry poller** — a new delta-sync loop reusing Phase 2's
   `GraphDeltaClient`, polling every employee mailbox for messages carrying
   the trigger category. Tracked via a new `sync_state.source_type` value
   (e.g. `enquiry_flag`) so its delta token is independent of Phase 2's own
   `email` content-indexing delta token on the same mailbox — the two
   polling loops watch the same mailboxes for different purposes and must
   not interfere with each other.
2. **Client matcher** — looks up the enquiry's sender address against
   `Client.email`. Attaches `client_id` if found; otherwise the enquiry is
   still processed and drafted, marked `no_client_match`, with the drafted
   reply including an explicit note asking the employee to confirm the
   client.
3. **Retriever** — for every enquiry, unconditionally fetches:
   - the matched client's accounts' most recent `HoldingsSnapshot` rows
     (skipped, naturally, if there's no client match), and
   - a hybrid pgvector + full-text search over `document_chunks`: the
     enquiry text is embedded via Ollama (reusing Phase 2's embedding
     client) and combined with a `ts_rank` full-text pass over the same
     table, returning the top-K chunks by combined score.

   There is no branching logic deciding which of these to run — always both,
   per the "always retrieve everything" decision. This is a deliberate
   simplification: the alternative (an agentic tool-calling loop where the
   LLM decides what to fetch) was considered and explicitly rejected in
   favor of this simpler, fully deterministic pipeline.
4. **Drafter** — sends the enquiry text, the retrieved holdings snapshot
   values, and the retrieved content chunks to the local LLM (Ollama),
   producing reply text via a single prompt/response call (no multi-turn
   tool use).
5. **Draft writer** — creates the reply as a real Outlook draft via Graph
   API (`createReply` followed by a body patch), addressed to the original
   sender and correctly threaded. Never sends.
6. **Audit logger** — writes the full audit record (see Data model) for
   every enquiry, whether it resulted in a successful draft or a logged
   failure.
7. **Outcome checker** — runs immediately after the enquiry poll in the same
   hourly scheduled run, and re-visits previously-created drafts still
   marked `pending` (from prior runs) to check their current state (still
   present as a draft / apparently sent / apparently discarded) and close
   the audit loop.

## Data model

```sql
CREATE TABLE enquiries (
  id                 serial PRIMARY KEY,
  mailbox            text NOT NULL,               -- employee mailbox that flagged it
  source_message_id  text NOT NULL,               -- Graph API message id
  client_id          int REFERENCES clients(client_id),  -- nullable: no match found
  status             text NOT NULL,                -- 'drafted' | 'no_client_match' | 'failed'
  created_at         timestamptz NOT NULL DEFAULT now(),
  processed_at       timestamptz,
  UNIQUE (mailbox, source_message_id)
);

CREATE TABLE enquiry_drafts (
  id                   serial PRIMARY KEY,
  enquiry_id           int NOT NULL REFERENCES enquiries(id),
  retrieved_holdings   jsonb,          -- snapshot values shown to the model, captured verbatim
  retrieved_chunk_ids  int[],          -- document_chunks.id values used as context
  draft_text           text NOT NULL,
  model_used           text NOT NULL,   -- e.g. 'llama3.3:70b'
  draft_message_id     text NOT NULL,   -- Graph API id of the created draft
  outcome              text NOT NULL DEFAULT 'pending',  -- 'pending' | 'sent' | 'edited_and_sent' | 'discarded'
  outcome_checked_at   timestamptz,
  created_at           timestamptz NOT NULL DEFAULT now()
);
```

Notes:
- `sync_state` (from Phase 2) gains a new `source_type` value for the
  category-poll delta token per mailbox — no schema change to that table
  itself, just a new logical source sharing it.
- `retrieved_holdings` stores the actual values shown to the model at draft
  time, not just a foreign key to the snapshot rows, since holdings change
  daily — the audit trail must reflect what the agent actually saw and said
  at the time, independent of what's true later.
- `enquiries.status = 'no_client_match'` is a valid, expected outcome (not a
  failure) — the enquiry is still drafted, just with a note for the
  employee. `'failed'` is reserved for genuine errors (Graph API down,
  Ollama unreachable, DB error).

## Data flow

Scheduled run (hourly) → for each employee mailbox: delta-poll for
new/changed messages carrying the trigger category (using the mailbox's
`enquiry_flag` delta token) → for each newly-flagged message not already in
`enquiries`: match client by sender email → fetch the matched client's
accounts' latest `HoldingsSnapshot` rows (if matched) → embed the enquiry
text and hybrid-search `document_chunks` → draft a reply via the local LLM
using the enquiry text plus everything retrieved → create an Outlook draft
reply via Graph API → write the full audit record (`enquiries` +
`enquiry_drafts`) → only after every message in that mailbox's batch has
been handled (successfully or logged as failed), advance that mailbox's
`enquiry_flag` delta token — same per-source-independence and
delta-token-advance-after-batch contract established in Phase 2.

In the same scheduled run, after the enquiry poll completes, the **outcome
checker** re-visits `enquiry_drafts` rows still `outcome = 'pending'` from
prior runs and checks each draft message's current state to update
`outcome` and `outcome_checked_at`.

## Error handling

Same per-item failure isolation as Phase 2: one enquiry's genuine failure
(Graph API error, Ollama unreachable, DB error — NOT a missing client match,
which is a valid outcome) is logged, alerts ops via the existing
`GraphClient.send_mail` mechanism, and does not block the rest of the batch
or that mailbox's delta token from advancing. Consistent with the "log +
alert + continue" idiom established in Phases 1 and 2.

## Testing strategy

- Unit tests for the client matcher against a seeded `Client` table.
- Unit tests for the retriever's holdings-fetch and hybrid-search queries
  against real Postgres via testcontainers, following Phase 1/2's pattern.
- Unit tests for the drafter against a **mocked** Ollama response — the test
  suite must not require a GPU or a running Ollama instance to run.
- An integration test for the full enquiry-to-draft flow with mocked Graph
  API, mocked Ollama, and real Postgres, proving: a flagged message with a
  matched client produces a correctly-threaded Outlook draft-creation call
  and a complete audit record; an unmatched sender still produces a draft
  with the "please confirm client" note; a failure in one enquiry doesn't
  block others in the same batch; the delta token only advances after the
  batch fully resolves.

## Out of scope for this phase

- Enforcing per-employee access control on content search (explicitly
  deferred again — draft-only plus mandatory human review is this phase's
  safety net, not query-time filtering).
- Real-time/webhook-driven triggering (hourly poll only).
- Automatically detecting which emails are client enquiries without a
  manual category flag.
- Actually sending emails — always human-initiated, in Outlook.
- Multi-turn conversation handling — each flagged email is treated as an
  independent enquiry; there is no memory of prior enquiries in the same
  thread beyond what's already visible in the email body itself.
