"""Client Liaison: the owner-confirmation step between a draft card and live seats.

Plain words: the extractors build a *draft* CARD.md from a business's website and
listings. Nothing in a draft is trusted until the owner says so. This module

1. picks a SHORT list of facts that still need the owner's word (hours, prices,
   policies, contact details, tone) from the draft card,
2. writes that list as one plain-text message for the owner's own line,
3. hands the message to a send gate that is CLOSED by default; when it is closed
   or no real transport is configured, the record says "not sent" and why,
4. reads the owner's structured reply ("1 yes", "2 Mon-Fri 9am-5pm", "3 no"),
5. writes the answers back into the card as owner-confirmed values with
   provenance (who, when, which channel), bumping version and hashes, and
6. answers the hold queue's one question: may anything be released yet?

Rules this module holds (checklist section 6 and business-card/0.2):

- Null stays null. An unanswered item is left exactly as it was and stays
  unconfirmed. "Yes" to an item we have no value for confirms nothing. "No"
  without a replacement clears the draft value to null; it never guesses.
- Inferred values never overwrite owner-confirmed ones: a field the owner already
  confirmed is never asked again and never changed by this module.
- Sends are real or absent. This module ships NO real transport. Every send is
  recorded as not sent unless a real transport is plugged in AND the gate
  (HELIX_LIAISON_SEND=1) is open AND the transport returned a provider id.
- The free-tier demo runs the same flow, but its answers stay on the draft:
  status never leaves "draft", provenance is marked demo, and release is always
  refused. The liaison itself calls no model on either path.

Standard library only, so it runs and tests offline.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

#: At most this many questions per message. "Short list" means short: an owner
#: answers seven items on a phone; thirty they ignore. The rest wait for the
#: next round (reported as "deferred").
MAX_ITEMS = 7

#: The env switch for real sends. Anything but exactly "1" keeps the gate closed.
SEND_GATE_ENV = "HELIX_LIAISON_SEND"

PAID = "paid"
DEMO = "demo"
MODES = (PAID, DEMO)

LIAISON_EXTRACTOR = "owner"
OWNER_SOURCES = {"owner", "extractor:owner"}

# -- canonical hashing (mirror of card-protocol implementations/python/canonical.py)


def _canon_numbers(v):
    if isinstance(v, dict):
        return {k: _canon_numbers(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_canon_numbers(x) for x in v]
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _prune(v):
    if isinstance(v, (list, tuple)):
        return [_prune(x) for x in v]
    if isinstance(v, dict):
        out = {}
        for k in sorted(v):
            pv = _prune(v[k])
            if pv == [] or pv == {}:
                continue
            out[k] = pv
        return out
    return v


ACTING_KEYS = ("identity", "voice", "offerings", "operations", "policies", "handoff", "knowledge")


def canonical_json(card: dict) -> str:
    body = {k: v for k, v in card.items() if k != "hash" and not k.startswith("_")}
    return json.dumps(_prune(_canon_numbers(body)), sort_keys=True, separators=(",", ":"))


def card_hash(card: dict) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(card).encode()).hexdigest()


def card_acting_hash(card: dict) -> str:
    acting = {k: card[k] for k in ACTING_KEYS if k in card}
    return "sha256:" + hashlib.sha256(canonical_json(acting).encode()).hexdigest()

def _hash_like(existing, h: str) -> str:
    """Keep the card's own hash spelling: compiled JSON cards store bare hex,
    CARD.md frontmatter stores "sha256:<hex>"."""
    if isinstance(existing, str) and existing and not existing.startswith("sha256:"):
        return h[len("sha256:"):]
    return h


# -- which facts need the owner


@dataclass
class Item:
    """One question on the short list. "number" is what the owner types."""

    number: int
    key: str            # provenance key, e.g. "operations.hours", "policies.refunds"
    label: str          # plain words shown to the owner
    kind: str           # "text" | "list" | "price"
    draft_value: Any    # what the draft says now; None means we don't know
    blocking: bool      # True when a draft value exists and is unconfirmed

    def to_dict(self) -> dict:
        return {"number": self.number, "key": self.key, "label": self.label, "kind": self.kind,
                "draft_value": self.draft_value, "blocking": self.blocking}


def _provenance(card: dict, key: str) -> dict:
    fp = card.get("field_provenance") or {}
    entry = fp.get(key)
    return entry if isinstance(entry, dict) else {}


def is_owner_confirmed(card: dict, key: str) -> bool:
    """True only for a real (non-demo) owner confirmation recorded on this key."""
    p = _provenance(card, key)
    if p.get("demo") or p.get("owner_rejected"):
        return False
    if p.get("owner_confirmed") is True:
        return True
    agent = p.get("extractor_agent") or p.get("extractorAgent")
    sources = p.get("sources") or []
    return agent in OWNER_SOURCES or any(s in OWNER_SOURCES for s in sources)


def _has_value(v: Any) -> bool:
    return v is not None and v != "" and v != [] and v != {}


# Order is priority: what a front desk is asked first comes first.
_IDENTITY_FIELDS = (("phone", "Your phone number"), ("address", "Your address"),
                    ("email", "Your email"), ("timezone", "Your time zone"))
_REQUIRED_POLICIES = ("refunds", "cancellations")


def _candidates(card: dict) -> list[tuple[str, str, str, Any]]:
    out: list[tuple[str, str, str, Any]] = []
    ops = card.get("operations") if isinstance(card.get("operations"), dict) else {}
    out.append(("operations.hours", "Your opening hours", "text", ops.get("hours")))
    for row in card.get("offerings") or []:
        if isinstance(row, dict) and row.get("name"):
            out.append(("offerings[%s].price" % row["name"], "Price of %s" % row["name"], "price",
                        row.get("price")))
    seen_topics = set()
    for pol in card.get("policies") or []:
        if isinstance(pol, dict) and pol.get("topic"):
            seen_topics.add(pol["topic"])
            label = "Your %s policy" % str(pol["topic"]).replace("_", " ")
            out.append(("policies.%s" % pol["topic"], label, "text", pol.get("rule")))
    for topic in _REQUIRED_POLICIES:
        if topic not in seen_topics:
            out.append(("policies.%s" % topic, "Your %s policy" % topic, "text", None))
    ident = card.get("identity") if isinstance(card.get("identity"), dict) else {}
    for name, label in _IDENTITY_FIELDS:
        out.append(("identity.%s" % name, label, "text", ident.get(name)))
    voice = card.get("voice") if isinstance(card.get("voice"), dict) else {}
    out.append(("voice.tone", "How you want to sound (tone)", "list", voice.get("tone")))
    out.append(("operations.channels", "How customers reach you (channels)", "list",
                ops.get("channels")))
    return out


def pending_items(card: dict) -> list[Item]:
    """Every fact that still needs the owner: unconfirmed, in priority order.

    Blocking items (a draft value nobody confirmed) come before optional ones
    (no value yet: the agent hands off on a null, so a null does not block).
    A field the owner rejected and left empty is not asked again.
    """
    raw = []
    for c in _candidates(card):
        if is_owner_confirmed(card, c[0]):
            continue
        p = _provenance(card, c[0])
        if p.get("owner_rejected") and not p.get("demo") and not _has_value(c[3]):
            continue
        raw.append(c)
    blocking = [c for c in raw if _has_value(c[3])]
    optional = [c for c in raw if not _has_value(c[3])]
    return [Item(i, key, label, kind, copy.deepcopy(value), _has_value(value))
            for i, (key, label, kind, value) in enumerate(blocking + optional, start=1)]


def build_confirmation_list(card: dict, max_items: int = MAX_ITEMS) -> tuple[list[Item], int]:
    """The short list for one message, and how many items wait for a later round."""
    items = pending_items(card)
    return items[:max_items], max(0, len(items) - max_items)


def _show(value: Any, kind: str) -> str:
    if not _has_value(value):
        return "we don't have this yet"
    if kind == "price":
        return "we have $%s" % value
    if isinstance(value, list):
        return "we have: " + ", ".join(str(v) for v in value)
    return "we have: %s" % value


def render_message(card: dict, items: list[Item]) -> str:
    """One plain-text message for the owner. No model, no invention."""
    name = (card.get("identity") or {}).get("name") or "your business"
    lines = ["Hi! Before %s's assistant goes live, please check these %d items." % (name, len(items)),
             ""]
    for it in items:
        lines.append("%d. %s: %s" % (it.number, it.label, _show(it.draft_value, it.kind)))
    lines += ["", "Reply one line per item:",
              "  <number> yes  - it's right",
              "  <number> <correct answer>  - fix it",
              "  <number> no  - it's wrong and we should not say it",
              "Leave out any item you're not sure about. Nothing goes live until you confirm."]
    return "\n".join(lines)


# -- parsing the owner's reply

YES = {"yes", "y", "ok", "okay", "correct", "right", "confirm", "confirmed", "yep", "yeah"}
NO = {"no", "n", "wrong", "remove", "delete", "nope"}


@dataclass
class Answer:
    number: int
    key: str
    action: str           # "confirm" | "set" | "reject" | "unclear"
    value: Any = None
    note: str = ""

    def to_dict(self) -> dict:
        return {"number": self.number, "key": self.key, "action": self.action,
                "value": self.value, "note": self.note}


_PRICE = re.compile(r"^\$?\s*(\d+(?:\.\d{1,2})?)$")


def _coerce(kind: str, text: str) -> tuple[Any, str]:
    text = text.strip()
    if kind == "price":
        m = _PRICE.match(text.replace(",", ""))
        if not m:
            return None, "not a price"
        n = float(m.group(1))
        return (int(n) if n.is_integer() else n), ""
    if kind == "list":
        parts = [p.strip() for p in text.split(",") if p.strip()]
        return (parts, "") if parts else (None, "empty")
    return text, ""


def parse_answers(reply, items: list[Item]) -> list[Answer]:
    """Turn the owner's reply into answers. Items not mentioned get no answer.

    "reply" is the text the owner sent, or an already-structured mapping
    {"1": "yes", "2": "Mon-Fri 9-5"} (e.g. from a form).
    """
    by_number = {it.number: it for it in items}
    pairs: list[tuple[int, str]] = []
    if isinstance(reply, dict):
        for k, v in reply.items():
            if str(k).strip().isdigit() and v is not None:
                pairs.append((int(str(k).strip()), str(v)))
    else:
        for line in str(reply).splitlines():
            m = re.match(r"^\s*#?(\d+)\s*[.):\-]?\s*(.*?)\s*$", line)
            if m:
                pairs.append((int(m.group(1)), m.group(2)))
    answers: dict[int, Answer] = {}
    for number, text in pairs:
        it = by_number.get(number)
        if it is None:
            continue  # a number we didn't ask about is ignored, never guessed at
        word = text.strip().lower().rstrip("!.")
        if word in YES:
            if _has_value(it.draft_value):
                answers[number] = Answer(number, it.key, "confirm", copy.deepcopy(it.draft_value))
            else:
                answers[number] = Answer(number, it.key, "unclear",
                                         note="yes to an item we have no value for")
        elif word in NO:
            answers[number] = Answer(number, it.key, "reject")
        elif not word:
            answers[number] = Answer(number, it.key, "unclear", note="empty answer")
        else:
            value, err = _coerce(it.kind, text)
            if err:
                answers[number] = Answer(number, it.key, "unclear", note=err)
            else:
                answers[number] = Answer(number, it.key, "set", value)
    return [answers[n] for n in sorted(answers)]


# -- writing answers back


def _set_value(card: dict, key: str, value: Any) -> None:
    if key.startswith("offerings[") and key.endswith("].price"):
        name = key[len("offerings["):-len("].price")]
        for row in card.get("offerings") or []:
            if isinstance(row, dict) and row.get("name") == name:
                row["price"] = value
                if value is not None:
                    row["confidence"] = 1
                return
        raise KeyError(key)
    if key.startswith("policies."):
        topic = key[len("policies."):]
        pols = card.setdefault("policies", [])
        for pol in pols:
            if isinstance(pol, dict) and pol.get("topic") == topic:
                pol["rule"] = value
                return
        if value is not None:
            pols.append({"topic": topic, "rule": value})
        return
    section, _, name = key.partition(".")
    if section not in ("identity", "operations", "voice") or not name:
        raise KeyError(key)
    target = card.get(section)
    if not isinstance(target, dict):
        target = card[section] = {}
    target[name] = value


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class ApplyResult:
    card: dict
    changed: list[str]
    unconfirmed: list[str]        # asked but not confirmed (unanswered, unclear, rejected, demo)
    changelog: dict | None        # one line for the card's changelog, None if nothing changed


def apply_answers(card: dict, items: list[Item], answers: list[Answer], *, confirmed_by: str,
                  channel: str, mode: str = PAID, at: str | None = None) -> ApplyResult:
    """Write answers back as a new card version. Never edits "card" in place.

    "confirmed_by" and "channel" are required and recorded on every field the
    owner touched. In demo mode the answers are written to the draft only.
    """
    if mode not in MODES:
        raise ValueError("unknown mode %r" % (mode,))
    if not confirmed_by or not channel:
        raise ValueError("confirmed_by and channel are required provenance")
    at = at or _now()
    new = copy.deepcopy(card)
    fp = new.setdefault("field_provenance", {})
    changed = []
    for a in answers:
        if a.action == "unclear":
            continue
        if is_owner_confirmed(card, a.key):
            continue  # never overwrite what the owner already confirmed
        item = next((it for it in items if it.key == a.key), None)
        if item is None:
            continue
        value = None if a.action == "reject" else a.value
        _set_value(new, a.key, value)
        prev = fp.get(a.key) if isinstance(fp.get(a.key), dict) else {}
        entry = {
            "sources": ["owner"],
            "confidence": 1,
            "extractor_agent": LIAISON_EXTRACTOR,
            "extracted_at": at,
            "inferred": False,
            "owner_confirmed": a.action != "reject" and mode == PAID,
            "confirmed_by": confirmed_by,
            "confirmed_at": at,
            "channel": channel,
            "method": "client-liaison",
            "answer": a.action,
            "previous": {"value": item.draft_value, "sources": prev.get("sources"),
                         "confidence": prev.get("confidence")},
        }
        if a.action == "reject":
            entry["owner_rejected"] = True
        if mode == DEMO:
            entry["demo"] = True
            entry["sources"] = ["owner:demo"]
            entry["extractor_agent"] = "owner:demo"
        fp[a.key] = entry
        changed.append(a.key)
    unconfirmed = [it.key for it in items
                   if (fp.get(it.key) or {}).get("owner_confirmed") is not True
                   or it.key not in changed]
    if not changed:
        return ApplyResult(copy.deepcopy(card), [], unconfirmed, None)
    old_version = card.get("version") or 1
    new["previous_version"] = old_version
    new["previous_hash"] = card.get("hash") or "none"
    new["version"] = old_version + 1
    new["created_at"] = at  # business-card/0.2: JSON created_at is the version time
    new["acting_hash"] = _hash_like(card.get("acting_hash"), card_acting_hash(new))
    new["status"] = _next_status(new, mode)
    new["hash"] = _hash_like(card.get("hash"), card_hash(new))
    who = "owner:%s via %s" % (confirmed_by, channel) + (" (demo, draft only)" if mode == DEMO else "")
    changelog = {"version": new["version"], "at": at, "who": who,
                 "what": "client liaison: " + ", ".join(changed)}
    return ApplyResult(new, changed, unconfirmed, changelog)


def _next_status(card: dict, mode: str) -> str:
    current = card.get("status") or "draft"
    if mode == DEMO:
        return "draft"
    if current == "live":
        return "live"
    if any(it.blocking for it in pending_items(card)):
        return "draft"
    return "owner-confirmed"


# -- the hold queue's question


def release_allowed(card: dict, mode: str = PAID) -> tuple[bool, str]:
    """May the hold queue release seats or outbound actions for this card?

    Yes only on the paid path, only when the card says owner-confirmed (or live),
    and only when no draft value is still waiting on the owner. The status is
    re-checked against the items so a hand-edited status cannot skip the owner.
    """
    if mode == DEMO:
        return False, "demo path stays on the draft card: nothing is released"
    if mode != PAID:
        return False, "unknown mode %r" % (mode,)
    status = card.get("status") or "draft"
    if status not in ("owner-confirmed", "live"):
        return False, "card status is %r: owner has not confirmed" % (status,)
    waiting = [it.key for it in pending_items(card) if it.blocking]
    if waiting:
        return False, "owner has not confirmed: " + ", ".join(waiting)
    return True, "owner-confirmed"


# -- sending, behind a gate


class Transport(Protocol):
    """A real way to reach the owner's own line. "send" must return the
    provider's message id, or raise. Returning without an id counts as not sent."""

    name: str

    def send(self, to: str, text: str) -> str: ...


@dataclass
class SendRecord:
    status: str                    # "sent" | "not-sent"
    reason: str                    # "" when sent; otherwise why not
    channel: str | None
    to: str | None
    provider_id: str | None = None
    at: str = field(default_factory=_now)

    def to_dict(self) -> dict:
        return {"status": self.status, "reason": self.reason, "channel": self.channel,
                "to": self.to, "provider_id": self.provider_id, "at": self.at}


def send_gate_open(env: dict | None = None) -> bool:
    return (os.environ if env is None else env).get(SEND_GATE_ENV) == "1"


def send_to_owner(text: str, to: str | None, transport: Transport | None,
                  env: dict | None = None, *, approval_receipt_id: str | None) -> SendRecord:
    """Send only when a person approved it in the hold queue (a signed approval
    receipt id), the gate is open, a real transport is configured, AND the
    transport returns a provider id. Every other outcome is recorded as not sent.

    Only the hold-queue executor (liaison_hold.run_executor_once) calls this,
    after it has claimed an approved hold."""
    channel = getattr(transport, "name", None) if transport is not None else None
    if not approval_receipt_id:
        return SendRecord("not-sent", "not approved in the hold queue", channel, to)
    if not send_gate_open(env):
        return SendRecord("not-sent", "gate closed (%s is not 1)" % SEND_GATE_ENV, channel, to)
    if transport is None:
        return SendRecord("not-sent", "no transport configured", None, to)
    if not to:
        return SendRecord("not-sent", "no owner contact on file", channel, None)
    try:
        provider_id = transport.send(to, text)
    except Exception as exc:  # a failed send is a failed send, never a success
        return SendRecord("not-sent", "transport error: %s" % type(exc).__name__, channel, to)
    if not provider_id:
        return SendRecord("not-sent", "transport returned no provider id", channel, to)
    return SendRecord("sent", "", channel, to, str(provider_id))


# -- one round, end to end


def start_round(card: dict, *, owner_contact: str | None, hold_queue=None,
                mode: str = PAID, max_items: int = MAX_ITEMS) -> dict:
    """Build the short list, render it, and put the message in the hold queue.

    Nothing is sent here. The message waits for a person's approval in the hold
    queue (SparkGatekeeper); only after approval does the executor
    (liaison_hold.run_executor_once) try a transport. "hold_queue" is anything
    with submit_owner_message(card, owner_contact, message, items) -> dict, such
    as liaison_hold.GatekeeperHoldQueue. Without one, the record says not-sent.
    Returns a plain record (safe to store) of what was asked and what happened."""
    if mode not in MODES:
        raise ValueError("unknown mode %r" % (mode,))
    items, deferred = build_confirmation_list(card, max_items)
    record = {"card_id": card.get("id"), "card_version": card.get("version"),
              "card_hash": card.get("hash"), "mode": mode,
              "items": [it.to_dict() for it in items], "deferred": deferred}
    if not items:
        record["message"] = None
        record["send"] = None
        return record
    message = render_message(card, items)
    record["message"] = message
    if hold_queue is None:
        record["send"] = {"status": "not-sent", "reason": "no hold queue configured",
                          "hold_id": None, "provider_id": None}
    else:
        record["send"] = hold_queue.submit_owner_message(card, owner_contact, message, items)
    return record


def items_from_record(record: dict) -> list[Item]:
    return [Item(d["number"], d["key"], d["label"], d["kind"], d["draft_value"], d["blocking"])
            for d in record.get("items") or []]


def main(argv: list[str] | None = None) -> int:
    """CLI. "ask" prints the round record (no transport is wired into the CLI,
    so the send is always recorded as not sent). "apply" writes answers."""
    import argparse
    ap = argparse.ArgumentParser(prog="liaison")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ask")
    a.add_argument("--card", required=True)
    a.add_argument("--owner-contact")
    a.add_argument("--demo", action="store_true")
    b = sub.add_parser("apply")
    b.add_argument("--card", required=True)
    b.add_argument("--round", required=True, help="record printed by 'ask'")
    b.add_argument("--reply", required=True, help="file with the owner's reply text")
    b.add_argument("--by", required=True)
    b.add_argument("--channel", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--demo", action="store_true")
    args = ap.parse_args(argv)
    with open(args.card) as fh:
        card = json.load(fh)
    mode = DEMO if args.demo else PAID
    if args.cmd == "ask":
        print(json.dumps(start_round(card, owner_contact=args.owner_contact, mode=mode), indent=2))
        return 0
    with open(args.round) as fh:
        items = items_from_record(json.load(fh))
    with open(args.reply) as fh:
        answers = parse_answers(fh.read(), items)
    res = apply_answers(card, items, answers, confirmed_by=args.by, channel=args.channel, mode=mode)
    with open(args.out, "w") as fh:
        json.dump(res.card, fh, indent=2)
    ok, why = release_allowed(res.card, mode)
    print(json.dumps({"changed": res.changed, "unconfirmed": res.unconfirmed,
                      "status": res.card.get("status"), "release_allowed": ok, "reason": why,
                      "changelog": res.changelog}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
