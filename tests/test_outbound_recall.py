"""出站回执账本与 `[[recall]]` 标记的回归测试：不连 QQ、不调模型。"""

import asyncio
import configparser
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from outbound import OutboundLog  # noqa: E402


class _FakeDC:
    def __init__(self):
        self.recalls = []
        self.sent = []

    async def recall(self, openid, msg_id):
        self.recalls.append((openid, msg_id))

    async def send_message(self, openid, text):
        self.sent.append((openid, text))

    async def send_markdown(self, openid, text):
        self.sent.append((openid, text))


class _FakeClient:
    def __init__(self):
        self.dc = _FakeDC()


class OutboundRecallTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "message_events.jsonl"
        self.log = OutboundLog(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_last_unrecalled_filters_scope_origin_and_age(self):
        self.log.record_send(scope="group", target="g", msg_id="m1", origin="model",
                             ts=time.time() - 50, text="旧")
        self.log.record_send(scope="group", target="g", msg_id="m2", origin="external",
                             ts=time.time() - 10, text="外部")
        self.log.record_send(scope="group", target="other", msg_id="m3",
                             origin="model", ts=time.time(), text="别的群")
        self.log.record_send(scope="dc", target="u", msg_id="m4",
                             origin="model", ts=time.time(), text="私信")
        rec = self.log.last_unrecalled("group", "g", 100, origin="model")
        self.assertEqual(rec["msg_id"], "m1")
        self.log.record_recall(scope="group", target="g", msg_id="m1", ok=True)
        self.assertIsNone(self.log.last_unrecalled("group", "g", 100, origin="model"))

    def test_reload_keeps_sends_and_recalls(self):
        self.log.record_send(scope="group", target="g", msg_id="m1",
                             origin="model", text="旧")
        self.log.record_recall(scope="group", target="g", msg_id="m1", ok=True)
        log2 = OutboundLog(self.path)
        self.assertIsNone(log2.last_unrecalled("group", "g", 100, origin="model"))
        lines = self.path.read_text("utf-8").splitlines()
        self.assertEqual(len(lines), 2)

    async def test_dc_recall_marker_removed_and_recall_called(self):
        cfg = configparser.ConfigParser()
        cfg.read_dict({"behavior": {"recall_window_seconds": "100"}})
        self.log.record_send(scope="dc", target="u", msg_id="old-id",
                             origin="model", text="说错了", ts=time.time() - 5)
        fake = _FakeClient()
        with mock.patch.object(main, "CONFIG", cfg), \
                mock.patch.object(main, "CLIENT", fake), \
                mock.patch.object(main, "OUTBOUND", self.log), \
                mock.patch.object(main, "BRAIN", None):
            text = await main.send_dc_text(
                "u", "[[recall:说错了]] 啊不对", decision_id="dec-new"
            )
        self.assertEqual(text, "啊不对")
        self.assertEqual(fake.dc.recalls, [("u", "old-id")])
        self.assertEqual(fake.dc.sent, [("u", "啊不对")])

    def test_media_callback_records_image_id(self):
        with mock.patch.object(main, "OUTBOUND", self.log):
            main._media_send_cb("group", "g", "dec-1")(
                "img-id", {"msg_id": "in", "msg_seq": 2,
                           "message_reference": {"message_id": "q"}}
            )
        rec = self.log.last_unrecalled("group", "g", 100, origin="model")
        self.assertEqual(rec["msg_id"], "img-id")
        self.assertEqual(rec["send_kind"], "image")


if __name__ == "__main__":
    unittest.main(verbosity=2)
