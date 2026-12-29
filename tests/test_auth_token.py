# -*- coding: utf-8 -*-
"""访问口令传递方式回归：仅接受 X-Token 请求头，拒绝 URL query 口令。"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app


class DummyHandler:
    def __init__(self, headers=None, path="/api/state", client="192.168.1.20"):
        self.headers = headers or {}
        self.path = path
        self.client_address = (client, 12345)

    def _token_ok(self):
        return app.Handler._token_ok(self)

    def _is_local(self):
        return app.Handler._is_local(self)


class TestTokenAuth(unittest.TestCase):
    @patch.object(app, "api_token", lambda: "s3cret-token")
    def test_header_token_ok(self):
        h = DummyHandler({"X-Token": "s3cret-token"})
        self.assertTrue(h._token_ok())

    @patch.object(app, "api_token", lambda: "s3cret-token")
    def test_query_token_rejected(self):
        h = DummyHandler({}, path="/api/state?token=s3cret-token")
        self.assertFalse(h._token_ok(), "URL query 中的口令不应被接受")

    @patch.object(app, "api_token", lambda: "s3cret-token")
    def test_wrong_or_missing_token_fails(self):
        self.assertFalse(DummyHandler({"X-Token": "wrong"})._token_ok())
        self.assertFalse(DummyHandler({})._token_ok())

    def test_is_local_only_loopback(self):
        self.assertTrue(DummyHandler(client="127.0.0.1")._is_local())
        self.assertTrue(DummyHandler(client="::1")._is_local())
        self.assertFalse(DummyHandler(client="192.168.1.20")._is_local())


if __name__ == "__main__":
    unittest.main()