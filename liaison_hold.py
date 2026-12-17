"""The liaison's own messages wait in the hold queue before any transport is called.

Plain words: the liaison never sends straight to the owner. It puts its message
into SparkGatekeeper's hold queue as an action proposal (the same contract Core
uses: agent-os/contracts/action-proposal.json, via POST /hold). A person approves
it there with a passkey, which mints a signed receipt. Only then can the liaison's
executor claim that approved hold (once) and try a transport. Even then the
local gate (HELIX_LIAISON_SEND=1) must be open and a real transport must return
a provider message id; otherwise nothing is recorded as sent.

This mirrors Core's HM-2 / HM-3 contract (helixmain branches hm-2-hold-handoff
and hm-3-email-executor):
  POST /hold                     -> 202 {"status": "held", "hold_id", "action_id"}
  GET  /executions/pending       -> approved holds with a signed receipt, not yet executed
  POST /held/:id/claim           -> 200 claimed record, 409 if not approved or already claimed
  POST /held/:id/execution       -> {"status": "sent"|"refused"|"failed", provider,
                                     provider_message_id, detail}
Those routes are in open Core PRs, not on Core's main yet.

No transport is wired: Bino has not picked the owner's channel. Standard
library only; the HTTP client is urllib.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import urllib.error
import urllib.request
from datetime import datetime, timezone

import liaison as L

TOOL = "liaison.owner_message"
CAPABILITY = "owner.confirmation"
TARGET = "owner-line"
OPERATION = "send"
RISK = "medium"
AGENT_ID = "client-liaison"
WORKER_ID = "helix-agent/client-liaison"

#: SparkGatekeeper base URL. Unset means NO hold queue: nothing is queued, so
#: nothing can ever be sent. There is deliberately no localhost default.
GATEKEEPER_ENV = "SPARK_GATEKEEPER_URL"

#: agent-os/contracts/action-proposal.json "required", and its id pattern.
PROPOSAL_REQUIRED = ("id", "organization_id", "agent_id", "task_id", "capability", "tool",
                     "target", "operation", "risk")
_ACT_ID = re.compile(r"^act_[a-z0-9]{8,}$")


class HoldError(RuntimeError):
    """The hold queue did not take the message. The message is NOT queued."""


def build_proposal(card: dict, owner_contact: str | None, message: str, items: list,
                   channel: str | None = None) -> dict:
    """An action-proposal for one liaison message. Card fields only when present;
    a missing organization id is refused, never invented."""
    org = card.get("organization_id")
    if not org:
        raise HoldError("card has no organization_id; refusing to invent one")
    p = {
        "id": "act_" + secrets.token_hex(8),
        "organization_id": org,
        "agent_id": AGENT_ID,
        "task_id": "tsk_" + secrets.token_hex(8),
        "capability": CAPABILITY,
        "tool": TOOL,
        "target": TARGET,
        "operation": OPERATION,
        "risk": RISK,
        "arguments": {
            "to": owner_contact,
            "channel": channel,          # null until Bino picks the owner's line
            "body": message,
            "item_keys": [getattr(it, "key", None) or it["key"] for it in items],
        },
        "proposed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if card.get("id"):
        p["card_id"] = card["id"]
    if isinstance(card.get("version"), int):
        p["card_version"] = card["version"]
    if card.get("acting_hash"):
        p["acting_hash"] = card["acting_hash"]
    validate_proposal(p)
    return p


def validate_proposal(p: dict) -> None:
    missing = [k for k in PROPOSAL_REQUIRED if not p.get(k)]
    if missing:
        raise HoldError("proposal is missing %s" % ", ".join(missing))
    if not _ACT_ID.match(p["id"]):
        raise HoldError("proposal id does not match ^act_[a-z0-9]{8,}$")
    if p["risk"] not in ("low", "medium", "high"):
        raise HoldError("bad risk")


class GatekeeperClient:
    """Tiny SparkGatekeeper client. Every failure raises; nothing is assumed."""

    def __init__(self, base_url: str, timeout: float = 10.0):
        if not base_url:
            raise ValueError("base_url required")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except (urllib.error.URLError, OSError) as exc:
            raise HoldError("gatekeeper unreachable: %s" % type(exc).__name__) from None
        try:
            return status, json.loads(raw.decode() or "null")
        except ValueError:
            return status, raw.decode(errors="replace")[:300]

    def submit_hold(self, proposal: dict) -> str:
        status, body = self._call("POST", "/hold", proposal)
        if status != 202 or not isinstance(body, dict) or not body.get("hold_id"):
            raise HoldError("gatekeeper /hold answered %s without a hold id" % status)
        return str(body["hold_id"])

    def pending_executions(self) -> list[dict]:
        status, body = self._call("GET", "/executions/pending")
        if status != 200 or not isinstance(body, list):
            raise HoldError("gatekeeper /executions/pending answered %s" % status)
        return body

    def claim(self, hold_id: str, worker_id: str = WORKER_ID) -> dict | None:
        status, body = self._call("POST", "/held/%s/claim" % hold_id, {"worker_id": worker_id})
        if status == 409:
            return None
        if status != 200 or not isinstance(body, dict):
            raise HoldError("gatekeeper claim answered %s" % status)
        return body

    def finish(self, hold_id: str, status: str, provider: str | None = None,
               provider_message_id: str | None = None, detail: str | None = None) -> dict:
        if status == "sent" and not provider_message_id:
            raise ValueError("a sent execution needs the provider_message_id")
        code, body = self._call("POST", "/held/%s/execution" % hold_id,
                                {"status": status, "provider": provider,
                                 "provider_message_id": provider_message_id, "detail": detail})
        if code != 200:
            raise HoldError("gatekeeper execution record answered %s" % code)
        return body if isinstance(body, dict) else {}


class GatekeeperHoldQueue:
    """What liaison.start_round calls: put the owner message on hold."""

    def __init__(self, client: GatekeeperClient, channel: str | None = None):
        self.client = client
        self.channel = channel

    def submit_owner_message(self, card: dict, owner_contact: str | None, message: str,
                             items: list) -> dict:
        out = {"status": "not-sent", "reason": "", "hold_id": None, "action_id": None,
               "provider_id": None}
        if not owner_contact:
            out["reason"] = "no owner contact on file"
            return out
        try:
            proposal = build_proposal(card, owner_contact, message, items, self.channel)
            out["action_id"] = proposal["id"]
            out["hold_id"] = self.client.submit_hold(proposal)
        except HoldError as exc:
            out["reason"] = "not queued: %s" % exc
            out["hold_id"] = None
            return out
        out["status"] = "held"
        out["reason"] = "waiting for a person's approval in the hold queue; not sent"
        return out


def hold_queue_from_env(env: dict | None = None, channel: str | None = None):
    url = (os.environ if env is None else env).get(GATEKEEPER_ENV, "").strip()
    return GatekeeperHoldQueue(GatekeeperClient(url), channel) if url else None


def run_executor_once(client: GatekeeperClient, transport, env: dict | None = None,
                      worker_id: str = WORKER_ID) -> list[dict]:
    """Deliver approved liaison holds, at most once each.

    Holds that are not approved never appear here (the gatekeeper lists only
    approved holds with a signed receipt). Before claiming, the local gate and
    the transport are checked; if either is missing the approved hold is left
    unclaimed for later, so an approval is not burned on a send that could not
    happen. After a claim: "sent" only with a provider id, otherwise "failed".
    """
    outcomes = []
    for row in client.pending_executions():
        try:
            action = json.loads(row.get("action_json") or "{}")
        except ValueError:
            continue
        if action.get("tool") != TOOL:
            continue  # other executors own other tools
        hold_id = row.get("id")
        if not L.send_gate_open(env):
            outcomes.append({"hold_id": hold_id, "status": "waiting",
                             "detail": "gate closed (%s is not 1)" % L.SEND_GATE_ENV})
            continue
        if transport is None:
            outcomes.append({"hold_id": hold_id, "status": "waiting",
                             "detail": "no transport configured"})
            continue
        claimed = client.claim(hold_id, worker_id)
        if claimed is None:
            outcomes.append({"hold_id": hold_id, "status": "skipped",
                             "detail": "not claimable (not approved, or already claimed)"})
            continue
        args = action.get("arguments") or {}
        rec = L.send_to_owner(args.get("body") or "", args.get("to"), transport, env,
                              approval_receipt_id=claimed.get("approval_receipt_id")
                              or row.get("approval_receipt_id"))
        if rec.status == "sent":
            client.finish(hold_id, "sent", rec.channel, rec.provider_id)
        else:
            client.finish(hold_id, "failed", rec.channel, None, rec.reason)
        outcomes.append({"hold_id": hold_id, "status": "sent" if rec.status == "sent" else "failed",
                         "detail": rec.reason, "provider_id": rec.provider_id})
    return outcomes
