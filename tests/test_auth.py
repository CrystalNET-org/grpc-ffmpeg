"""Tests for the worker's token check.

Run from the repository root, with the gRPC stubs generated into gen/ (see
CONTRIBUTING.md):
    PYTHONPATH=gen python -m unittest discover tests
"""
import unittest
from unittest import mock

import worker_module
from worker_module import FakeContext

worker = worker_module.load()


class TokenTest(unittest.TestCase):
    def accepts(self, *metadata):
        self.assertTrue(worker.is_authorized(FakeContext(metadata=metadata)), metadata)

    def rejects(self, *metadata):
        # ... and the log says so
        with self.assertLogs(worker.logger, "WARNING"):
            self.assertFalse(worker.is_authorized(FakeContext(metadata=metadata)), metadata)

    def test_with_a_token(self):
        with mock.patch.object(worker, "VALID_TOKEN", "secret"):
            self.accepts(("authorization", "Bearer secret"))
            self.accepts(("authorization", "secret"))
            self.accepts(("user-agent", "x"), ("authorization", "Bearer secret"))

            self.rejects()
            self.rejects(("authorization", ""))
            self.rejects(("authorization", "Bearer "))
            self.rejects(("authorization", "Bearer secre"))
            self.rejects(("authorization", "Bearer secrets"))
            self.rejects(("authorization", "Bearer secret "))
            self.rejects(("authorization", "bearer secret"))
            self.rejects(("authorization", "Bearer Bearer secret"))
            self.rejects(("x-authorization", "Bearer secret"))
            self.rejects(("authorization-bin", b"secret"))
            # The first authorization value decides
            self.rejects(("authorization", "Bearer wrong"), ("authorization", "Bearer secret"))

    def test_a_token_that_looks_like_the_prefix(self):
        with mock.patch.object(worker, "VALID_TOKEN", "Bearer x"):
            self.accepts(("authorization", "Bearer Bearer x"))
            self.rejects(("authorization", "x"))

    def test_without_a_token_every_call_passes(self):
        # Running without one is decided at startup (ALLOW_UNAUTHENTICATED)
        with mock.patch.object(worker, "VALID_TOKEN", ""):
            self.accepts()
            self.accepts(("authorization", "anything"))


if __name__ == "__main__":
    unittest.main()
