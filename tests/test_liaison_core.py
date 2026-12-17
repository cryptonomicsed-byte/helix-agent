"""Liaison -> Core: the propose/confirm body and Core's hash-chained changelog.

Golden vectors below were produced by running helixmain's own
dna-foundry/api/src/services/changelog.ts (HelixMain/Helixmain main 6283c6f)
under Node 24, so the Python ports are checked against Core's real code, not
against themselves. Set HELIX_CORE_CHANGELOG_TS to a copy of that file saved
with a .mts suffix to also run Core's verifyChain live on a chain built here.
"""
import copy
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import liaison as L  # noqa: E402
import liaison_core as C  # noqa: E402

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "santinos_demo_card_v4.json"
AT = "2026-12-16T23:59:00Z"

# Core changelog.ts output for two appendChange calls (see module docstring).
GOLDEN = [
    {"version": 1, "timestamp": "2026-12-17T04:43:00.671Z",
     "fieldsChanged": ["field_provenance.operations.hours", "operations.hours"],
     "previousHash": "0" * 64,
     "entryHash": "9b27054213891bcee62f48b7cceffc75af6f2bc9ad0546ddaa83b729c33dc94c"},
    {"version": 2, "timestamp": "2026-12-17T04:43:00.684Z", "fieldsChanged": ["policies"],
     "previousHash": "9b27054213891bcee62f48b7cceffc75af6f2bc9ad0546ddaa83b729c33dc94c",
     "entryHash": "f9d4563aa8c6fd489403a5ecb4837e89e3fe6f02fccaae1b9981bb81fc66915a"},
]


def core_apply_card_patch(card, body, now):
    """Reference port of helixmain applyCardPatch (index.ts): shallow-merge
    sections one level, replace arrays/scalars, stamp confirm keys with owner
    provenance, bump version, set updated_at. Test-only."""
    card = copy.deepcopy(card)
    for k, v in body["patch"].items():
        if isinstance(v, dict) and isinstance(card.get(k), dict):
            card[k] = {**card[k], **v}
        else:
            card[k] = v
    if body.get("confirm"):
        fp = card.setdefault("field_provenance", {})
        for key in body["confirm"]:
            fp[key] = {**(fp.get(key) or {}), "sources": ["owner"], "confidence": 1,
                       "extractorAgent": "owner", "extractedAt": now, "inferred": False}
    card["version"] = (card.get("version") or 1) + 1
    card["updated_at"] = now
    return card


def demo_card():
    return json.loads(FIXTURE.read_text())


def liaison_result(card, reply, mode=L.PAID):
    items, _ = L.build_confirmation_list(card)
    return L.apply_answers(card, items, L.parse_answers(reply, items), confirmed_by="Owner Name",
                           channel="sms", mode=mode, at=AT)


class GoldenChain(unittest.TestCase):
    def test_entry_hash_matches_cores_own_output(self):
        for e in GOLDEN:
            self.assertEqual(C.changelog_entry_hash(e["previousHash"], e["version"], e["timestamp"],
                                                    e["fieldsChanged"]), e["entryHash"])

    def test_verify_accepts_cores_chain_and_rejects_tampering(self):
        log = {"entries": copy.deepcopy(GOLDEN), "headHash": GOLDEN[-1]["entryHash"]}
        self.assertEqual(C.verify_changelog(log), (True, ""))
        bad = copy.deepcopy(log)
        bad["entries"][0]["fieldsChanged"] = ["operations.hours"]
        self.assertFalse(C.verify_changelog(bad)[0])
        bad = copy.deepcopy(log)
        bad["headHash"] = GOLDEN[0]["entryHash"]
        self.assertFalse(C.verify_changelog(bad)[0])

    def test_diff_matches_cores_diffcards(self):
        self.assertEqual(C.diff_cards({"a": {"b": 1, "c": [1]}, "d": 2},
                                      {"a": {"b": 2, "c": [1, 2]}, "e": None}),
                         ["a.b", "a.c", "d", "e"])


class ProposalBody(unittest.TestCase):
    def test_exact_cardpatchbody_shape(self):
        card = demo_card()
        res = liaison_result(card, "1 Mon-Sun 11am-9pm\n2 yes\n3 no")
        body = C.to_core_proposal(card, res)
        self.assertEqual(sorted(body), sorted(C.PATCH_BODY_KEYS))
        self.assertEqual(body["author"], "owner")
        self.assertIn("sms", body["summary"])
        for k in ("version", "hash", "acting_hash", "previous_hash", "id", "updated_at"):
            self.assertNotIn(k, body["patch"])

    def test_confirm_lists_only_real_confirmations(self):
        card = demo_card()
        items, _ = L.build_confirmation_list(card)
        res = liaison_result(card, "1 yes\n2 no")
        body = C.to_core_proposal(card, res)
        self.assertEqual(body["confirm"], [items[0].key])
        self.assertNotIn(items[1].key, body["confirm"])

    def test_null_stays_null_and_unanswered_is_absent(self):
        card = demo_card()
        items, _ = L.build_confirmation_list(card)
        tone = [it for it in items if it.key == "voice.tone"][0]
        res = liaison_result(card, "%d no" % tone.number)
        body = C.to_core_proposal(card, res)
        self.assertIsNone(body["patch"]["voice"]["tone"])
        self.assertEqual(set(body["patch"]), {"voice", "field_provenance"})
        self.assertEqual(body["confirm"], [])

    def test_demo_is_never_proposed(self):
        card = demo_card()
        res = liaison_result(card, "1 yes", mode=L.DEMO)
        with self.assertRaises(ValueError):
            C.to_core_proposal(card, res)

    def test_nothing_answered_is_not_proposed(self):
        card = demo_card()
        with self.assertRaises(ValueError):
            C.to_core_proposal(card, liaison_result(card, "hi"))


class AppliedByCore(unittest.TestCase):
    def _round(self, card, reply):
        res = liaison_result(card, reply)
        body = C.to_core_proposal(card, res)
        now = "2026-12-17T05:00:00.000Z"
        return res, body, core_apply_card_patch(card, body, now)

    def test_core_card_says_what_the_liaison_card_says(self):
        card = demo_card()
        p = [it for it in L.pending_items(card) if it.kind == "price"][0]
        res, body, core = self._round(card, "1 Mon-Sun 11am-9pm\n2 yes\n4 no\n%d $12.50" % p.number
                                      if p.number <= L.MAX_ITEMS else "1 Mon-Sun 11am-9pm\n2 yes\n4 no")
        ok, h = C.acting_layer_matches(res.card, core)
        self.assertTrue(ok)
        self.assertEqual(L._hash_like(res.card["acting_hash"], h), res.card["acting_hash"])
        self.assertEqual(core["version"], card["version"] + 1)

    def test_who_when_channel_survive_cores_confirm_stamp(self):
        card = demo_card()
        res, body, core = self._round(card, "1 yes")
        prov = core["field_provenance"]["operations.hours"]
        self.assertEqual(prov["sources"], ["owner"])
        self.assertEqual(prov["extractorAgent"], "owner")
        self.assertEqual((prov["confirmed_by"], prov["channel"], prov["confirmed_at"]),
                         ("Owner Name", "sms", AT))
        self.assertTrue(L.is_owner_confirmed(core, "operations.hours"))

    def test_rounds_chain_through_cores_changelog_and_verify(self):
        card, log = demo_card(), {"entries": [], "headHash": C.GENESIS_HASH}
        for i in range(10):
            if not any(it.blocking for it in L.pending_items(card)):
                break
            items, _ = L.build_confirmation_list(card)
            blocking = [it for it in items if it.blocking]
            # First round the owner answers one item only, so the chain has links.
            reply = "\n".join("%d yes" % it.number for it in (blocking[:1] if i == 0 else blocking))
            res, body, core = self._round(card, reply)
            fields = C.diff_cards(card, core)
            self.assertTrue(any(f.startswith("field_provenance.%s" % items[0].key) for f in fields))
            self.assertIn("version", fields)
            C.append_changelog_entry(log, fields, "owner-confirmed", body["author"],
                                     "2026-12-17T05:%02d:00.000Z" % i, body["summary"])
            card = core
        self.assertEqual(card["status"], "owner-confirmed")
        self.assertTrue(L.release_allowed(card)[0])
        self.assertEqual(C.verify_changelog(log), (True, ""))
        self.assertGreaterEqual(len(log["entries"]), 2)
        self.assertTrue(all(o["price"] is None for o in card["offerings"]))
        self._live_core_verify(log)

    def _live_core_verify(self, log):
        ts = os.environ.get("HELIX_CORE_CHANGELOG_TS")
        node = shutil.which("node")
        if not ts or not node:
            return
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "changelog.json"
            path.write_text(json.dumps({"cardId": "dna_c1640d90", "companyId": "santinos", **log}))
            script = pathlib.Path(d) / "v.mts"
            script.write_text("import { verifyChain } from %s;\n"
                              "console.log(JSON.stringify(await verifyChain(%s)));\n"
                              % (json.dumps(ts), json.dumps(str(path))))
            out = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60)
            self.assertEqual(json.loads(out.stdout.strip().splitlines()[-1]), {"valid": True},
                             out.stderr)


if __name__ == "__main__":
    unittest.main()
