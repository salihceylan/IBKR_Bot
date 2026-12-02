import unittest
from unittest.mock import Mock

from ibkr_bot.telegram import handle


class MonitorTests(unittest.TestCase):
    def test_other_chats_cannot_probe_gateway(self):
        probe = Mock()
        for chat in ({"type": "private", "id": 2}, {"type": "group", "id": 1}):
            self.assertIsNone(handle({"chat":chat,"text":"/gateway"}, "1", "DUTEST", probe))
        probe.assert_not_called()

    def test_gateway_failure_is_reported_without_raw_exception(self):
        msg = {"chat":{"type":"private","id":1},"text":"/gateway"}
        self.assertIn("doğrulanamadı", handle(msg, "1", "DUTEST", Mock(side_effect=RuntimeError("private"))))
        self.assertIn("doğrulandı", handle(msg, "1", "DUTEST", Mock()))
