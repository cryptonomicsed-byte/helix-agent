# Client Liaison (owner confirmation)

Checklist section 6. Module: liaison.py. Tests: tests/test_liaison.py.

## What it does, in plain words

The extractors build a **draft** card from a business's website and listings.
A draft is a guess until the owner says otherwise. The Client Liaison is the
step that asks the owner:

1. **Pick a short list.** From the draft card it picks the facts nobody has
   confirmed yet: opening hours, prices, policies (refunds and cancellations are
   always asked), phone/address/email/time zone, tone, and channels. Facts the
   draft already has a value for come first, because the agent must not say an
   unconfirmed fact. At most 7 per message; the rest wait for the next round.
2. **Write one message.** Plain text, no model. An unknown value shows as "we
   don't have this yet", never a made-up one.
3. **Hold it for approval.** The message is never sent straight away. It goes
   into SparkGatekeeper's hold queue as an action proposal (see "Hold queue"
   below). Only after a person approves it there can the executor try a
   transport, and only with HELIX_LIAISON_SEND=1 and a real transport that hands
   back a provider message id. Every other case is recorded as not sent. **No**
   real transport is wired.
4. **Read the reply.** One line per item: "1 yes", "2 Mon-Fri 9am-5pm",
   "3 no". A structured form answer ({"1": "yes"}) works the same way.
   - "yes" confirms the draft value. "yes" to an item we have no value for
     confirms nothing.
   - A new value replaces the draft value. A price must look like a price
     ("12.50" or "$12.50"), or it is left alone.
   - "no" clears the draft value to null, so the agent hands off instead of
     saying it. It is not asked again.
   - Anything not answered stays exactly as it was, and stays unconfirmed.
5. **Write back.** Each answered field gets owner provenance: confirmed_by,
   confirmed_at, channel, method "client-liaison", the answer, and the previous
   value and source. The card gets a new version, previous_version,
   previous_hash, and recomputed hash and acting_hash (same canonical hashing as
   card-protocol; the test proves it reproduces the demo card's own hashes).
   A field the owner already confirmed is never changed.
6. **Release check.** release_allowed(card) is the hold queue's question.
   It says yes only when the card is owner-confirmed (or live) **and** no draft
   value is still waiting on the owner. Status flips to owner-confirmed only when
   every draft value has been confirmed, fixed, or rejected. A hand-edited status
   does not pass the check.

## Free-tier demo

Same short list, same message, same parsing. But the answers stay on the draft:
provenance is marked demo, status stays "draft", and release is always refused.
A demo answer never counts as an owner confirmation later. The liaison calls no
model on either path, so "free models only" holds trivially here; the seats the
demo uses are chosen elsewhere.

## CLI

    python liaison.py ask --card card.json --owner-contact <contact> [--demo] > round.json
    python liaison.py apply --card card.json --round round.json --reply reply.txt \
        --by "<owner name>" --channel sms --out card.v2.json [--demo]

The CLI never has a transport, so "ask" always records the send as not-sent.

## What Core (helixmain) owns

- **The hold queue itself.** SparkGatekeeper's polarity gate already denies
  deploy/publish/send for a draft card. Core decides whether it also calls this
  check (or ports it) before releasing seats, so a card whose status says
  owner-confirmed but still has unconfirmed draft values is held.
- **The canonical card write.** dna-foundry's propose/confirm routes and the
  changelog ledger. This module returns the new card and one changelog line; it
  does not write to Core's store.
- **The owner's contact and line.** Captured by Core's orchestrator entry point
  (URL + owner contact).

## Open questions

- Which transport is the owner's "line": SMS, WhatsApp, Nostr DM, email, or a
  phone call? Nothing real is wired until that is decided and approved.
- Should the liaison's own message also go through SparkGatekeeper's hold queue
  (needs a human approval) before it reaches the owner?
- Which fields must be confirmed before going live? Today: every field the draft
  has a value for. Null fields (for example unknown prices) are asked but don't
  block, because the agent hands off on a null.

## Handing the result to Core (liaison_core.py)

Core (helixmain dna-foundry) owns the canonical card. A change is proposed
(POST /cards/:id/propose) and then confirmed
(POST /cards/:id/proposals/:pid/confirm). to_core_proposal(before, result) builds
exactly Core's CardPatchBody: {patch, confirm, author, summary}.

- patch holds only what the owner's answers changed. identity, operations and
  voice go as partial objects, because Core merges them one level deep.
  offerings and policies go as whole arrays, because Core replaces arrays. The
  liaison's field_provenance entries (who, when, channel) ride along, and status
  is included only when the liaison changed it.
- confirm lists only the real confirmations. A rejected item is null in the patch
  and is not in confirm. Unanswered items are left out completely.
- Demo results are refused: the demo never reaches Core's card.
- Version, hashes, ids and timestamps are never in the patch. Core owns them.

Core's changelog chain is ported exactly: changelog_entry_hash,
append_changelog_entry, verify_changelog and diff_cards. The tests pin golden
vectors produced by running Core's own changelog.ts under Node. With
HELIX_CORE_CHANGELOG_TS set to a .mts copy of that file, the tests also run Core's
verifyChain live on a chain built from liaison rounds.

What Core's confirm step does not do yet (see the PR): recompute the card's
hash, acting_hash and previous_hash, or record previous_version.

## Hold queue: the liaison's own messages (liaison_hold.py)

The confirmation loop is the only human gate in the pipeline, and the liaison's
own message to the owner waits in that gate too.

1. start_round(..., hold_queue=GatekeeperHoldQueue(client)) builds an
   action-proposal (agent-os/contracts/action-proposal.json: tool
   liaison.owner_message, operation send, risk medium, plus card_id,
   card_version and acting_hash) and POSTs it to SparkGatekeeper /hold.
   The record says "held" with the hold id. Nothing is sent.
2. A person approves the hold with a passkey, and the gatekeeper mints a signed
   receipt.
3. run_executor_once(client, transport) lists approved holds
   (GET /executions/pending). It keeps only its own tool. If the gate is closed
   or there's no transport, it leaves the hold unclaimed ("waiting"), so the
   approval isn't used up. Otherwise it claims the hold once
   (POST /held/:id/claim), calls the transport, and records
   POST /held/:id/execution: "sent" only with the provider id, otherwise "failed".

SPARK_GATEKEEPER_URL unset means no hold queue at all, and every message is
not sent. There is no localhost default. /hold, /executions/pending, claim and
execution are in Core's open HM-2 and HM-3 PRs, not on Core's main yet.
