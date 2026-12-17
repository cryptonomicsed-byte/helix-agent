"""TEST DOUBLES ONLY. Never import this from production code.

FakeTransportForTestsOnly stands in for a real owner-line transport so the
liaison's send gate can be tested offline. It sends nothing anywhere: it only
remembers what it was asked to send. tests/test_liaison.py checks that liaison.py
never references this file.
"""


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
