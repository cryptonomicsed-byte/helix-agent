"""Client Liaison (checklist section 6): short list, structured answers written back
as owner-confirmed with provenance, hold release only after confirmation, gated
sends never simulated, demo path identical but draft-only, null stays null.

Offline: standard library only; no relay, no network, no model.
"""
import contextlib
import copy
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import liaison as L  # noqa: E402
from liaison_test_doubles import FakeTransportForTestsOnly  # noqa: E402

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "santinos_demo_card_v4.json"
OPEN = {L.SEND_GATE_ENV: "1"}
CLOSED = {}
AT = "2026-12-16T23:59:00Z"
RCPT = "rcpt_test_only"


def demo_card():
    with FIXTURE.open() as fh:
        return json.load(fh)


def answer_all_yes(card, mode=L.PAID, by="owner-test", channel="test"):
    items, _ = L.build_confirmation_list(card)
    reply = "\n".join("%d yes" % it.number for it in items if it.blocking)
    answers = L.parse_answers(reply, items)
    return L.apply_answers(card, items, answers, confirmed_by=by, channel=channel, mode=mode, at=AT)


class Hashing(unittest.TestCase):
    def test_reproduces_the_compiled_cards_own_hashes(self):
        card = demo_card()
        self.assertEqual(L._hash_like(card["hash"], L.card_hash(card)), card["hash"])
        self.assertEqual(L._hash_like(card["acting_hash"], L.card_acting_hash(card)),
                         card["acting_hash"])


class ShortList(unittest.TestCase):
    def test_list_is_short_blocking_first_and_counts_the_rest(self):
        card = demo_card()
        items, deferred = L.build_confirmation_list(card)
        self.assertLessEqual(len(items), L.MAX_ITEMS)
        self.assertEqual(len(items) + deferred, len(L.pending_items(card)))
        self.assertGreater(deferred, 0)
        flags = [it.blocking for it in L.pending_items(card)]
        self.assertEqual(flags, sorted(flags, reverse=True))
        self.assertEqual(items[0].key, "operations.hours")

    def test_null_is_shown_as_unknown_never_filled(self):
        card = demo_card()
        nulls = [it for it in L.pending_items(card) if not it.blocking]
        self.assertTrue(any(it.kind == "price" for it in nulls))
        msg = L.render_message(card, nulls[:3])
        self.assertIn("we don't have this yet", msg)
        self.assertNotIn("$None", msg)
        for it in nulls:
            self.assertIsNone(it.draft_value)

    def test_owner_confirmed_fields_are_not_asked_again(self):
        card = demo_card()
        card["field_provenance"]["operations.hours"] = {"sources": ["owner"], "confidence": 1}
        keys = [it.key for it in L.pending_items(card)]
        self.assertNotIn("operations.hours", keys)

    def test_missing_required_policies_are_asked_with_no_value(self):
        card = demo_card()
        card["policies"] = [p for p in card["policies"] if p["topic"] != "refunds"]
        item = [it for it in L.pending_items(card) if it.key == "policies.refunds"][0]
        self.assertIsNone(item.draft_value)
        self.assertFalse(item.blocking)


class Parsing(unittest.TestCase):
    def setUp(self):
        self.card = demo_card()
        self.items = L.pending_items(self.card)
        self.price = [it for it in self.items if it.kind == "price"][0]

    def test_yes_set_no_and_ignored(self):
        p = self.price.number
        reply = "1 yes\n2. Call us within 24 hours for a refund.\n3 no\n%d $12.50\n99 yes\nthanks!" % p
        got = {a.number: a for a in L.parse_answers(reply, self.items)}
        self.assertEqual(got[1].action, "confirm")
        self.assertEqual(got[1].value, self.items[0].draft_value)
        self.assertEqual((got[2].action, got[2].value), ("set", "Call us within 24 hours for a refund."))
        self.assertEqual(got[3].action, "reject")
        self.assertEqual((got[p].action, got[p].value), ("set", 12.5))
        self.assertNotIn(99, got)
        self.assertEqual(len(got), 4)

    def test_yes_to_a_null_item_confirms_nothing(self):
        got = L.parse_answers("%d yes" % self.price.number, self.items)
        self.assertEqual(got[0].action, "unclear")

    def test_bad_price_is_unclear_not_guessed(self):
        got = L.parse_answers("%d about ten bucks" % self.price.number, self.items)
        self.assertEqual(got[0].action, "unclear")
        self.assertIsNone(got[0].value)

    def test_structured_mapping_works_like_text(self):
        a = L.parse_answers({"1": "yes", "3": "no"}, self.items)
        b = L.parse_answers("1 yes\n3 no", self.items)
        self.assertEqual([x.to_dict() for x in a], [x.to_dict() for x in b])

    def test_list_fields_split_on_commas(self):
        tone = [it for it in self.items if it.key == "voice.tone"][0]
        got = L.parse_answers("%d warm, quick" % tone.number, self.items)
        self.assertEqual(got[0].value, ["warm", "quick"])


class WriteBack(unittest.TestCase):
    def test_provenance_version_and_hashes(self):
        card = demo_card()
        before = copy.deepcopy(card)
        items, _ = L.build_confirmation_list(card)
        answers = L.parse_answers("1 Mon-Sun 11am-9pm\n2 yes", items)
        res = L.apply_answers(card, items, answers, confirmed_by="Owner Name",
                              channel="sms", at=AT)
        self.assertEqual(card, before, "input card must not be edited in place")
        new = res.card
        self.assertEqual(new["operations"]["hours"], "Mon-Sun 11am-9pm")
        prov = new["field_provenance"]["operations.hours"]
        for k, v in {"confirmed_by": "Owner Name", "channel": "sms", "confirmed_at": AT,
                     "owner_confirmed": True, "sources": ["owner"], "method": "client-liaison",
                     "inferred": False, "answer": "set"}.items():
            self.assertEqual(prov[k], v, k)
        self.assertEqual(prov["previous"]["value"], before["operations"]["hours"])
        self.assertEqual(new["field_provenance"][items[1].key]["answer"], "confirm")
        self.assertEqual(new["version"], before["version"] + 1)
        self.assertEqual(new["previous_version"], before["version"])
        self.assertEqual(new["previous_hash"], before["hash"])
        self.assertEqual(new["hash"], L._hash_like(before["hash"], L.card_hash(new)))
        self.assertEqual(new["acting_hash"], L._hash_like(before["acting_hash"], L.card_acting_hash(new)))
        self.assertNotEqual(new["acting_hash"], before["acting_hash"])
        self.assertEqual(res.changelog["version"], new["version"])
        self.assertIn("owner:Owner Name via sms", res.changelog["who"])

    def test_unanswered_items_stay_exactly_as_they_were(self):
        card = demo_card()
        items, _ = L.build_confirmation_list(card)
        res = L.apply_answers(card, items, L.parse_answers("1 yes", items),
                              confirmed_by="o", channel="sms", at=AT)
        for it in items[1:]:
            self.assertEqual(res.card["field_provenance"].get(it.key),
                             card["field_provenance"].get(it.key))
            self.assertIn(it.key, res.unconfirmed)
        self.assertEqual(res.card["policies"], card["policies"])

    def test_reject_clears_to_null_and_is_not_a_confirmation(self):
        card = demo_card()
        items, _ = L.build_confirmation_list(card)
        tone = [it for it in items if it.key == "voice.tone"][0]
        res = L.apply_answers(card, items, L.parse_answers("%d no" % tone.number, items),
                              confirmed_by="o", channel="sms", at=AT)
        self.assertIsNone(res.card["voice"]["tone"])
        prov = res.card["field_provenance"]["voice.tone"]
        self.assertTrue(prov["owner_rejected"])
        self.assertFalse(prov["owner_confirmed"])
        self.assertNotIn("voice.tone", [it.key for it in L.pending_items(res.card)])

    def test_nothing_answered_changes_nothing(self):
        card = demo_card()
        items, _ = L.build_confirmation_list(card)
        res = L.apply_answers(card, items, L.parse_answers("hello?", items),
                              confirmed_by="o", channel="sms", at=AT)
        self.assertEqual(res.card, card)
        self.assertIsNone(res.changelog)

    def test_owner_confirmed_value_is_never_overwritten(self):
        card = demo_card()
        items, _ = L.build_confirmation_list(card)
        card["field_provenance"]["operations.hours"] = {"sources": ["owner"]}
        res = L.apply_answers(card, items, L.parse_answers("1 Closed forever", items),
                              confirmed_by="o", channel="sms", at=AT)
        self.assertEqual(res.card["operations"]["hours"], card["operations"]["hours"])

    def test_provenance_is_required(self):
        card = demo_card()
        items, _ = L.build_confirmation_list(card)
        with self.assertRaises(ValueError):
            L.apply_answers(card, items, [], confirmed_by="", channel="sms")
        with self.assertRaises(ValueError):
            L.apply_answers(card, items, [], confirmed_by="o", channel="")


class HoldRelease(unittest.TestCase):
    def test_draft_releases_nothing(self):
        ok, why = L.release_allowed(demo_card())
        self.assertFalse(ok)
        self.assertIn("draft", why)

    def test_partial_confirmation_releases_nothing(self):
        card = demo_card()
        items, _ = L.build_confirmation_list(card)
        res = L.apply_answers(card, items, L.parse_answers("1 yes", items),
                              confirmed_by="o", channel="sms", at=AT)
        self.assertEqual(res.card["status"], "draft")
        self.assertFalse(L.release_allowed(res.card)[0])

    def test_rounds_until_every_draft_value_is_confirmed_then_release(self):
        card = demo_card()
        for _ in range(10):
            if not any(it.blocking for it in L.pending_items(card)):
                break
            self.assertFalse(L.release_allowed(card)[0])
            card = answer_all_yes(card).card
        self.assertEqual(card["status"], "owner-confirmed")
        ok, why = L.release_allowed(card)
        self.assertTrue(ok, why)
        # Null prices were never confirmed or filled: they stay null.
        self.assertTrue(all(o["price"] is None for o in card["offerings"]))

    def test_hand_edited_status_cannot_skip_the_owner(self):
        card = demo_card()
        card["status"] = "owner-confirmed"
        ok, why = L.release_allowed(card)
        self.assertFalse(ok)
        self.assertIn("owner has not confirmed", why)


class DemoPath(unittest.TestCase):
    def test_same_list_and_message_as_paid(self):
        card = demo_card()
        paid = L.start_round(card, owner_contact="owner-line", mode=L.PAID)
        demo = L.start_round(card, owner_contact="owner-line", mode=L.DEMO)
        self.assertEqual(paid["items"], demo["items"])
        self.assertEqual(paid["message"], demo["message"])

    def test_demo_answers_stay_on_the_draft(self):
        card = demo_card()
        for _ in range(10):
            card = answer_all_yes(card, mode=L.DEMO).card
        self.assertEqual(card["status"], "draft")
        prov = card["field_provenance"]["operations.hours"]
        self.assertTrue(prov["demo"])
        self.assertFalse(prov["owner_confirmed"])
        self.assertFalse(L.is_owner_confirmed(card, "operations.hours"))
        ok, why = L.release_allowed(card, mode=L.DEMO)
        self.assertFalse(ok)
        self.assertIn("demo", why)
        self.assertFalse(L.release_allowed(card, mode=L.PAID)[0])


class SendGate(unittest.TestCase):
    def test_closed_by_default_and_transport_not_touched(self):
        fake = FakeTransportForTestsOnly()
        saved = os.environ.pop(L.SEND_GATE_ENV, None)
        try:
            rec = L.send_to_owner("hi", "owner-line", fake, approval_receipt_id=RCPT)
        finally:
            if saved is not None:
                os.environ[L.SEND_GATE_ENV] = saved
        self.assertEqual(rec.status, "not-sent")
        self.assertIn("gate closed", rec.reason)
        self.assertEqual(fake.calls, [])

    def test_no_approval_means_no_send_even_with_everything_else_ready(self):
        fake = FakeTransportForTestsOnly()
        for rid in (None, ""):
            rec = L.send_to_owner("hi", "owner-line", fake, env=OPEN, approval_receipt_id=rid)
            self.assertEqual((rec.status, rec.reason), ("not-sent", "not approved in the hold queue"))
        self.assertEqual(fake.calls, [])

    def test_gate_value_must_be_exactly_1(self):
        for v in ("true", "yes", "0", ""):
            self.assertFalse(L.send_gate_open({L.SEND_GATE_ENV: v}))

    def test_open_gate_without_transport_is_not_sent(self):
        rec = L.send_to_owner("hi", "owner-line", None, env=OPEN, approval_receipt_id=RCPT)
        self.assertEqual((rec.status, rec.reason), ("not-sent", "no transport configured"))

    def test_no_owner_contact_is_not_sent(self):
        fake = FakeTransportForTestsOnly()
        rec = L.send_to_owner("hi", None, fake, env=OPEN, approval_receipt_id=RCPT)
        self.assertEqual(rec.status, "not-sent")
        self.assertEqual(fake.calls, [])

    def test_transport_error_or_missing_id_is_not_sent(self):
        boom = FakeTransportForTestsOnly(raise_exc=ConnectionError("down"))
        self.assertEqual(L.send_to_owner("hi", "x", boom, env=OPEN, approval_receipt_id=RCPT).status, "not-sent")
        blank = FakeTransportForTestsOnly(provider_id="")
        rec = L.send_to_owner("hi", "x", blank, env=OPEN, approval_receipt_id=RCPT)
        self.assertEqual((rec.status, rec.provider_id), ("not-sent", None))

    def test_sent_only_with_a_provider_id(self):
        fake = FakeTransportForTestsOnly(provider_id="abc123")
        rec = L.send_to_owner("hi", "owner-line", fake, env=OPEN, approval_receipt_id=RCPT)
        self.assertEqual((rec.status, rec.provider_id, rec.channel), ("sent", "abc123", "test-double"))
        self.assertEqual(fake.calls, [("owner-line", "hi")])

    def test_round_records_the_real_outcome(self):
        rec = L.start_round(demo_card(), owner_contact="owner-line")
        self.assertEqual(rec["send"]["status"], "not-sent")
        self.assertIsNone(rec["send"]["provider_id"])

    def test_nothing_to_ask_means_no_message(self):
        card = demo_card()
        for it in L.pending_items(card):
            card["field_provenance"][it.key] = {"sources": ["owner"]}
        rec = L.start_round(card, owner_contact="x", hold_queue=object())
        self.assertIsNone(rec["message"])
        self.assertIsNone(rec["send"])


class ProductionPathsAreClean(unittest.TestCase):
    def test_liaison_never_references_the_test_double(self):
        src = (REPO_ROOT / "liaison.py").read_text()
        for word in ("FakeTransport", "liaison_test_doubles", "test-double"):
            self.assertNotIn(word, src)

    def test_cli_round_trip_records_not_sent(self):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                L.main(["ask", "--card", str(FIXTURE), "--owner-contact", "owner-line"])
            record = json.loads(out.getvalue())
            self.assertEqual(record["send"]["status"], "not-sent")
            (d / "round.json").write_text(json.dumps(record))
            (d / "reply.txt").write_text("1 yes\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                L.main(["apply", "--card", str(FIXTURE), "--round", str(d / "round.json"),
                        "--reply", str(d / "reply.txt"), "--by", "o", "--channel", "sms",
                        "--out", str(d / "card.json")])
            summary = json.loads(out.getvalue())
            self.assertEqual(summary["changed"], ["operations.hours"])
            self.assertFalse(summary["release_allowed"])
            self.assertEqual(json.loads((d / "card.json").read_text())["status"], "draft")


if __name__ == "__main__":
    unittest.main()
