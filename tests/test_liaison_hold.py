"""The liaison's own messages wait in the hold queue; no transport before approval.

Offline: the gatekeeper is a local test double (127.0.0.1) and the transport is
a test double. No real message can leave.
"""
import json
import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import liaison as L  # noqa: E402
import liaison_hold as H  # noqa: E402
from liaison_test_doubles import (FakeSparkGatekeeperForTestsOnly,  # noqa: E402
                                  FakeTransportForTestsOnly)

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "santinos_demo_card_v4.json"
OPEN = {L.SEND_GATE_ENV: "1"}


def demo_card():
    return json.loads(FIXTURE.read_text())


class Base(unittest.TestCase):
    def setUp(self):
        self.gk = FakeSparkGatekeeperForTestsOnly()
        self.client = H.GatekeeperClient(self.gk.url, timeout=5)
        self.queue = H.GatekeeperHoldQueue(self.client)
        self.transport = FakeTransportForTestsOnly(provider_id="prov-1")

    def tearDown(self):
        self.gk.close()

    def round(self, mode=L.PAID):
        return L.start_round(demo_card(), owner_contact="owner-line", hold_queue=self.queue,
                             mode=mode)


class Queueing(Base):
    def test_round_is_held_not_sent(self):
        rec = self.round()
        self.assertEqual(rec["send"]["status"], "held")
        self.assertIsNone(rec["send"]["provider_id"])
        self.assertIn("not sent", rec["send"]["reason"])
        self.assertEqual(self.transport.calls, [])
        hold = self.gk.holds[rec["send"]["hold_id"]]
        self.assertEqual(hold["status"], "pending")

    def test_proposal_matches_the_action_proposal_contract(self):
        rec = self.round()
        p = self.gk.holds[rec["send"]["hold_id"]]["proposal"]
        for k in H.PROPOSAL_REQUIRED:
            self.assertTrue(p.get(k), k)
        self.assertRegex(p["id"], r"^act_[a-z0-9]{8,}$")
        card = demo_card()
        self.assertEqual((p["organization_id"], p["card_id"], p["card_version"], p["acting_hash"]),
                         (card["organization_id"], card["id"], card["version"], card["acting_hash"]))
        self.assertEqual((p["tool"], p["operation"], p["risk"]), (H.TOOL, "send", "medium"))
        self.assertEqual(p["arguments"]["body"], rec["message"])
        self.assertIsNone(p["arguments"]["channel"], "no channel is invented")
        self.assertEqual(p["arguments"]["item_keys"], [i["key"] for i in rec["items"]])

    def test_demo_uses_the_same_hold(self):
        rec = self.round(mode=L.DEMO)
        self.assertEqual(rec["send"]["status"], "held")

    def test_no_hold_queue_means_not_sent(self):
        rec = L.start_round(demo_card(), owner_contact="owner-line")
        self.assertEqual((rec["send"]["status"], rec["send"]["reason"]),
                         ("not-sent", "no hold queue configured"))

    def test_env_without_url_gives_no_hold_queue(self):
        self.assertIsNone(H.hold_queue_from_env({}))
        self.assertIsInstance(H.hold_queue_from_env({H.GATEKEEPER_ENV: self.gk.url}),
                              H.GatekeeperHoldQueue)

    def test_refused_or_unreachable_gatekeeper_is_not_sent(self):
        self.gk.hold_status = 500
        rec = self.round()
        self.assertEqual(rec["send"]["status"], "not-sent")
        self.assertIsNone(rec["send"]["hold_id"])
        dead = H.GatekeeperHoldQueue(H.GatekeeperClient("http://127.0.0.1:9", timeout=2))
        rec = L.start_round(demo_card(), owner_contact="x", hold_queue=dead)
        self.assertEqual(rec["send"]["status"], "not-sent")
        self.assertIn("unreachable", rec["send"]["reason"])

    def test_org_mismatch_is_not_sent(self):
        self.gk.org = "org_someone_else"
        self.assertEqual(self.round()["send"]["status"], "not-sent")

    def test_missing_org_is_refused_not_invented(self):
        card = demo_card()
        del card["organization_id"]
        rec = L.start_round(card, owner_contact="x", hold_queue=self.queue)
        self.assertEqual(rec["send"]["status"], "not-sent")
        self.assertEqual(self.gk.holds, {})

    def test_no_owner_contact_is_not_queued(self):
        rec = L.start_round(demo_card(), owner_contact=None, hold_queue=self.queue)
        self.assertEqual(rec["send"]["status"], "not-sent")
        self.assertEqual(self.gk.holds, {})


class Executor(Base):
    def test_unapproved_hold_never_reaches_the_transport(self):
        self.round()
        self.assertEqual(H.run_executor_once(self.client, self.transport, OPEN), [])
        self.assertEqual(self.transport.calls, [])

    def test_approved_but_gate_closed_waits_unclaimed(self):
        hid = self.round()["send"]["hold_id"]
        self.gk.approve(hid)
        out = H.run_executor_once(self.client, self.transport, {})
        self.assertEqual(out[0]["status"], "waiting")
        self.assertEqual(self.transport.calls, [])
        self.assertNotIn(hid, self.gk.executions, "approval must not be burned")

    def test_approved_but_no_transport_waits_unclaimed(self):
        hid = self.round()["send"]["hold_id"]
        self.gk.approve(hid)
        out = H.run_executor_once(self.client, None, OPEN)
        self.assertEqual((out[0]["status"], out[0]["detail"]), ("waiting", "no transport configured"))
        self.assertNotIn(hid, self.gk.executions)

    def test_approved_gate_open_transport_sends_once_with_provider_id(self):
        rec = self.round()
        hid = rec["send"]["hold_id"]
        self.gk.approve(hid)
        out = H.run_executor_once(self.client, self.transport, OPEN)
        self.assertEqual((out[0]["status"], out[0]["provider_id"]), ("sent", "prov-1"))
        self.assertEqual(self.transport.calls, [("owner-line", rec["message"])])
        e = self.gk.executions[hid]
        self.assertEqual((e["status"], e["provider_message_id"]), ("sent", "prov-1"))
        self.assertEqual(H.run_executor_once(self.client, self.transport, OPEN), [])
        self.assertEqual(len(self.transport.calls), 1)

    def test_no_provider_id_or_error_is_failed_never_sent(self):
        for t in (FakeTransportForTestsOnly(provider_id=""),
                  FakeTransportForTestsOnly(raise_exc=ConnectionError("down"))):
            hid = self.round()["send"]["hold_id"]
            self.gk.approve(hid)
            out = H.run_executor_once(self.client, t, OPEN)
            self.assertEqual(out[-1]["status"], "failed")
            self.assertEqual(self.gk.executions[hid]["status"], "failed")
            self.assertIsNone(self.gk.executions[hid].get("provider_message_id"))

    def test_other_tools_are_left_alone(self):
        self.gk.holds["hold_x"] = {"proposal": {"id": "act_00000000", "tool": "email.send"},
                                   "status": "approved", "receipt": "r", "org": "o"}
        self.assertEqual(H.run_executor_once(self.client, self.transport, OPEN), [])
        self.assertNotIn("hold_x", self.gk.executions)

    def test_client_refuses_a_sent_record_without_id(self):
        with self.assertRaises(ValueError):
            self.client.finish("hold_1", "sent", "x", None)


class ProductionPathsAreClean(unittest.TestCase):
    def test_hold_module_never_references_test_doubles(self):
        src = (REPO_ROOT / "liaison_hold.py").read_text()
        for word in ("FakeTransport", "FakeSparkGatekeeper", "liaison_test_doubles"):
            self.assertNotIn(word, src)

    def test_start_round_has_no_transport_parameter(self):
        import inspect
        self.assertNotIn("transport", inspect.signature(L.start_round).parameters)


if __name__ == "__main__":
    unittest.main()
