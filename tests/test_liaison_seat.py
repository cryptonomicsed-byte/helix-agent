"""Client Liaison seat entry point: the commands an OpenBot instance runs."""
import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import liaison as L  # noqa: E402
import liaison_seat as S  # noqa: E402
from liaison_test_doubles import FakeSparkGatekeeperForTestsOnly  # noqa: E402

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "santinos_demo_card_v4.json"
SEAT_JSON = REPO_ROOT / "seats" / "client-liaison.seat.json"


def run(argv, env):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = S.main(argv, env)
    return code, json.loads(out.getvalue())


class SeatFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = pathlib.Path(self.tmp.name)
        self.env = {"HELIX_CARD": str(FIXTURE), "HELIX_LIAISON_STATE_DIR": str(self.state),
                    "HELIX_LIAISON_OWNER_CONTACT": "owner-line"}

    def tearDown(self):
        self.tmp.cleanup()

    def reply(self, text, env=None):
        f = self.state / "reply.txt"
        f.write_text(text)
        return run(["reply", "--reply-file", str(f), "--by", "Owner Name", "--channel", "sms"],
                   env or self.env)

    def test_status_on_a_draft(self):
        code, out = run(["status"], self.env)
        self.assertEqual(code, 0)
        self.assertEqual(out["status"], "draft")
        self.assertFalse(out["release_allowed"])
        self.assertIn("operations.hours", out["waiting_on_owner"])
        self.assertFalse(out["hold_queue_set"])

    def test_ask_without_hold_queue_records_not_sent(self):
        code, out = run(["ask"], self.env)
        self.assertEqual(out["send"]["status"], "not-sent")
        self.assertTrue(pathlib.Path(out["round"]).exists())

    def test_ask_with_hold_queue_is_held(self):
        gk = FakeSparkGatekeeperForTestsOnly()
        try:
            code, out = run(["ask"], dict(self.env, SPARK_GATEKEEPER_URL=gk.url))
            self.assertEqual(out["send"]["status"], "held")
            self.assertIn(out["send"]["hold_id"], gk.holds)
            code, out = run(["deliver"], dict(self.env, SPARK_GATEKEEPER_URL=gk.url,
                                              HELIX_LIAISON_SEND="1"))
            self.assertEqual(out["outcomes"], [], "not approved: nothing to deliver")
            gk.approve(list(gk.holds)[0])
            code, out = run(["deliver"], dict(self.env, SPARK_GATEKEEPER_URL=gk.url,
                                              HELIX_LIAISON_SEND="1"))
            self.assertEqual(out["outcomes"][0]["status"], "waiting")
            self.assertEqual(out["outcomes"][0]["detail"], "no transport configured")
            self.assertEqual(gk.executions, {})
        finally:
            gk.close()

    def test_reply_writes_card_version_and_core_proposal(self):
        run(["ask"], self.env)
        code, out = self.reply("1 yes\n2 no")
        self.assertEqual(code, 0)
        card = json.loads(pathlib.Path(out["card"]).read_text())
        self.assertEqual(card["version"], 5)
        prop = json.loads(pathlib.Path(out["proposal"]).read_text())
        self.assertEqual(sorted(prop["body"]), ["author", "confirm", "patch", "summary"])
        self.assertEqual(prop["body"]["confirm"], ["operations.hours"])
        self.assertFalse(out["release_allowed"])
        code, st = run(["status"], self.env)
        self.assertEqual(st["version"], 5, "the seat continues from its newest card")

    def test_full_confirmation_through_the_seat_releases(self):
        for _ in range(10):
            _, st = run(["status"], self.env)
            if not st["waiting_on_owner"]:
                break
            _, asked = run(["ask"], self.env)
            rnd = json.loads(pathlib.Path(asked["round"]).read_text())
            self.reply("\n".join("%d yes" % i["number"] for i in rnd["items"] if i["blocking"]))
        _, st = run(["status"], self.env)
        self.assertEqual(st["status"], "owner-confirmed")
        self.assertTrue(st["release_allowed"])

    def test_stale_round_is_refused(self):
        run(["ask"], self.env)
        self.reply("1 yes")
        code, out = self.reply("2 yes")
        self.assertEqual(code, 2)
        self.assertIn("ask again", out["error"])

    def test_demo_seat_writes_no_core_proposal_and_never_releases(self):
        env = dict(self.env, HELIX_LIAISON_MODE="demo")
        run(["ask"], env)
        code, out = self.reply("1 yes", env)
        self.assertIsNone(out["proposal"])
        self.assertEqual(out["status"], "draft")
        self.assertFalse(out["release_allowed"])

    def test_missing_required_env_is_a_named_refusal(self):
        code, out = run(["status"], {"HELIX_CARD": str(FIXTURE)})
        self.assertEqual(code, 2)
        self.assertIn("HELIX_LIAISON_STATE_DIR", out["error"])


class SeatDefinition(unittest.TestCase):
    def setUp(self):
        self.seat = json.loads(SEAT_JSON.read_text())

    def test_points_at_a_real_entry_point_and_real_env_names(self):
        self.assertEqual(self.seat["entry_point"]["command"][-1], "liaison_seat.py")
        self.assertTrue((REPO_ROOT / "liaison_seat.py").exists())
        src = "".join((REPO_ROOT / f).read_text()
                      for f in ("liaison_seat.py", "liaison.py", "liaison_hold.py"))
        for name in self.seat["env"]["required"] + self.seat["env"]["optional"]:
            self.assertIn(name, src, name)
        self.assertEqual(set(self.seat["entry_point"]["subcommands"]),
                         {"status", "ask", "reply", "deliver"})

    def test_no_line_role_or_tools_are_invented(self):
        self.assertIsNone(self.seat["owner_line"])
        self.assertIsNone(self.seat["binding_template"]["role"])
        self.assertEqual(self.seat["tools"], [])
        self.assertFalse(self.seat["write_tools"])

    def test_binding_channel_is_in_the_contract_enum(self):
        for ch in self.seat["binding_template"]["channels"]:
            self.assertIn(ch, ("messaging", "phone", "video", "transaction"))


if __name__ == "__main__":
    unittest.main()
