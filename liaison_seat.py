"""Client Liaison seat: one entry point an OpenBot instance (or cron) can run.

Plain words: in each client's own OpenBot instance, the Client Liaison is one of
the FACTORY seats. It is not a chat agent. It runs short commands:

  python liaison_seat.py status    what the card says, what still needs the owner
  python liaison_seat.py ask       build the short list and put it in the hold queue
  python liaison_seat.py reply --reply-file F --by NAME --channel CH
                                   read the owner's answers, write the new card
                                   version and the proposal for Core
  python liaison_seat.py deliver   send approved messages (no transport is wired,
                                   so today this always reports "waiting")

Everything it writes goes under HELIX_LIAISON_STATE_DIR, so the instance's
liaison history (rounds, card versions, proposals) travels with the client
when they take their instance. Nothing is deployed by this file.

Env (names only, no values in code):
  HELIX_CARD                 path to the card JSON (required)
  HELIX_LIAISON_STATE_DIR    where rounds/, cards/, proposals/ live (required)
  HELIX_LIAISON_OWNER_CONTACT  the owner's contact on their line (null until set)
  HELIX_LIAISON_MODE         "paid" (default) or "demo"
  SPARK_GATEKEEPER_URL       hold queue; unset means nothing is queued or sent
  HELIX_LIAISON_SEND         "1" opens the local send gate (still needs approval
                             and a real transport)
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import liaison as L
import liaison_core as C
import liaison_hold as H

SEAT_FILE = Path(__file__).resolve().parent / "seats" / "client-liaison.seat.json"


class SeatError(RuntimeError):
    pass


def _env(env, name, required=False):
    v = (env.get(name) or "").strip()
    if required and not v:
        raise SeatError("%s is not set" % name)
    return v or None


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)
    return path


class Seat:
    def __init__(self, env=None):
        env = dict(os.environ if env is None else env)
        self.env = env
        self.state = Path(_env(env, "HELIX_LIAISON_STATE_DIR", True))
        self.mode = _env(env, "HELIX_LIAISON_MODE") or L.PAID
        if self.mode not in L.MODES:
            raise SeatError("HELIX_LIAISON_MODE must be paid or demo")
        self.owner_contact = _env(env, "HELIX_LIAISON_OWNER_CONTACT")
        self.card_path = Path(_env(env, "HELIX_CARD", True))

    def card(self) -> dict:
        """The newest card: the latest version this seat wrote, else HELIX_CARD."""
        cards = sorted((self.state / "cards").glob("card.v*.json"),
                       key=lambda p: int(p.stem.split(".v")[1]))
        return json.loads((cards[-1] if cards else self.card_path).read_text())

    def status(self) -> dict:
        card = self.card()
        pending = L.pending_items(card)
        ok, why = L.release_allowed(card, self.mode)
        return {"card_id": card.get("id"), "version": card.get("version"),
                "status": card.get("status"), "mode": self.mode,
                "waiting_on_owner": [i.key for i in pending if i.blocking],
                "unknown_optional": [i.key for i in pending if not i.blocking],
                "release_allowed": ok, "reason": why,
                "owner_contact_set": bool(self.owner_contact),
                "hold_queue_set": bool(_env(self.env, H.GATEKEEPER_ENV))}

    def ask(self) -> dict:
        card = self.card()
        record = L.start_round(card, owner_contact=self.owner_contact,
                               hold_queue=H.hold_queue_from_env(self.env), mode=self.mode)
        path = _write(self.state / "rounds" / ("round-v%s-%s.json" % (card.get("version"), _stamp())),
                      record)
        return {"round": str(path), "items": len(record["items"]), "deferred": record["deferred"],
                "send": record["send"]}

    def latest_round(self) -> Path:
        rounds = sorted((self.state / "rounds").glob("round-*.json"))
        if not rounds:
            raise SeatError("no round has been asked yet")
        return rounds[-1]

    def reply(self, reply_text: str, by: str, channel: str) -> dict:
        card = self.card()
        round_path = self.latest_round()
        record = json.loads(round_path.read_text())
        if record.get("card_version") != card.get("version"):
            raise SeatError("the latest round asked about card v%s but the card is v%s; ask again"
                            % (record.get("card_version"), card.get("version")))
        items = L.items_from_record(record)
        answers = L.parse_answers(reply_text, items)
        res = L.apply_answers(card, items, answers, confirmed_by=by, channel=channel, mode=self.mode)
        out = {"changed": res.changed, "unconfirmed": res.unconfirmed,
               "status": res.card.get("status"), "card": None, "proposal": None,
               "answers": [a.to_dict() for a in answers]}
        if res.changed:
            out["card"] = str(_write(self.state / "cards" / ("card.v%s.json" % res.card["version"]),
                                     res.card))
            if self.mode == L.PAID:
                out["proposal"] = str(_write(
                    self.state / "proposals" / ("propose-v%s.json" % res.card["version"]),
                    {"card_id": card.get("id"), "body": C.to_core_proposal(card, res),
                     "changelog": res.changelog}))
        ok, why = L.release_allowed(res.card, self.mode)
        out.update(release_allowed=ok, reason=why)
        _write(self.state / "replies" / ("reply-v%s-%s.json" % (card.get("version"), _stamp())), out)
        return out

    def deliver(self, transport=None) -> dict:
        url = _env(self.env, H.GATEKEEPER_ENV)
        if not url:
            return {"outcomes": [], "detail": "no hold queue configured; nothing to deliver"}
        return {"outcomes": H.run_executor_once(H.GatekeeperClient(url), transport, self.env)}


def main(argv=None, env=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="liaison_seat", description="Client Liaison seat")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("ask")
    r = sub.add_parser("reply")
    r.add_argument("--reply-file", required=True)
    r.add_argument("--by", required=True)
    r.add_argument("--channel", required=True)
    sub.add_parser("deliver")
    args = ap.parse_args(argv)
    try:
        seat = Seat(env)
        if args.cmd == "status":
            out = seat.status()
        elif args.cmd == "ask":
            out = seat.ask()
        elif args.cmd == "reply":
            out = seat.reply(Path(args.reply_file).read_text(), args.by, args.channel)
        else:
            out = seat.deliver(transport=None)  # no transport is wired; see docs
    except (SeatError, H.HoldError, ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    print(json.dumps(dict(ok=True, **out), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
