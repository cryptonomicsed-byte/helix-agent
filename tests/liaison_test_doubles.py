"""TEST DOUBLES ONLY. Never import this from production code.

FakeTransportForTestsOnly stands in for a real owner-line transport so the
liaison's send gate can be tested offline. It sends nothing anywhere: it only
remembers what it was asked to send. tests/test_liaison.py checks that liaison.py
never references this file.
"""
import json


class FakeTransportForTestsOnly:
    name = "test-double"

    def __init__(self, provider_id="test-msg-1", raise_exc=None):
        self.provider_id = provider_id
        self.raise_exc = raise_exc
        self.calls = []

    def send(self, to, text):
        self.calls.append((to, text))
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.provider_id



class FakeSparkGatekeeperForTestsOnly:
    """TEST DOUBLE of SparkGatekeeper's hold routes (HM-2/HM-3 contract), served
    on 127.0.0.1 by a local http.server thread. It approves only when a test
    calls approve(); nothing leaves the machine."""

    def __init__(self, hold_status=202, org=None):
        import http.server
        import threading
        self.holds = {}
        self.executions = {}
        self.hold_status = hold_status
        self.org = org
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                raw = json.dumps(body).encode() if not isinstance(body, str) else body.encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"null")

            def do_GET(self):
                if self.path == "/executions/pending":
                    rows = [dict(id=h, org_id=v["org"], action_id=v["proposal"]["id"],
                                 action_json=json.dumps(v["proposal"]),
                                 approval_receipt_id=v["receipt"])
                            for h, v in outer.holds.items()
                            if v["status"] == "approved" and h not in outer.executions]
                    return self._send(200, rows)
                self._send(404, "not found")

            def do_POST(self):
                body = self._body()
                parts = self.path.strip("/").split("/")
                if self.path == "/hold":
                    if outer.hold_status != 202:
                        return self._send(outer.hold_status, {"status": "error"})
                    if outer.org and body.get("organization_id") != outer.org:
                        return self._send(403, {"status": "denied"})
                    hid = "hold_%d" % (len(outer.holds) + 1)
                    outer.holds[hid] = {"proposal": body, "status": "pending", "receipt": None,
                                        "org": body.get("organization_id")}
                    return self._send(202, {"status": "held", "hold_id": hid,
                                            "action_id": body.get("id")})
                if len(parts) == 3 and parts[0] == "held" and parts[2] == "claim":
                    h = outer.holds.get(parts[1])
                    if not h or h["status"] != "approved" or parts[1] in outer.executions:
                        return self._send(409, "not claimable")
                    outer.executions[parts[1]] = {"status": "claimed", "worker_id": body["worker_id"],
                                                  "approval_receipt_id": h["receipt"]}
                    return self._send(200, dict(hold_id=parts[1], **outer.executions[parts[1]]))
                if len(parts) == 3 and parts[0] == "held" and parts[2] == "execution":
                    e = outer.executions.get(parts[1])
                    if body.get("status") not in ("sent", "refused", "failed"):
                        return self._send(400, "bad status")
                    if body["status"] == "sent" and not body.get("provider_message_id"):
                        return self._send(400, "sent needs provider_message_id")
                    if not e or e["status"] != "claimed":
                        return self._send(409, "no claimed execution")
                    e.update(body)
                    return self._send(200, dict(hold_id=parts[1], **e))
                self._send(404, "not found")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def approve(self, hold_id, receipt="rcpt_test_only"):
        self.holds[hold_id]["status"] = "approved"
        self.holds[hold_id]["receipt"] = receipt

    def close(self):
        self.server.shutdown()
        self.server.server_close()
