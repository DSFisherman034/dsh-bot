"""DSH 主动沉默/空回复时不要触发本地兜底；只有真正报错才兜底。"""

import asyncio
import configparser
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402


class _FakeMemory:
    def max_id(self, group):
        return 1

    def recent_messages(self, group, minutes=90, limit=40):
        return []


class _FakeBrain:
    def __init__(self):
        self.calls = []

    async def respond(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return "兜底回复"


class FallbackRulesTest(unittest.IsolatedAsyncioTestCase):
    async def _run(self, outcome, brain):
        cfg = configparser.ConfigParser()
        cfg.read_dict({
            "dsh": {"attach_images": "true"},
            "behavior": {"quote_mode": "auto"},
        })
        sent = []

        async def fake_ask(group, instruction, who="", message=None,
                           with_images=False, trigger="unknown"):
            main.LAST_DECISION_OUTCOME[group] = outcome
            return None

        async def fake_send(*args, **kwargs):
            sent.append((args, kwargs))
            return True

        with mock.patch.object(main, "CONFIG", cfg), \
                mock.patch.object(main, "MEMORY", _FakeMemory()), \
                mock.patch.object(main, "BRIDGE", object()), \
                mock.patch.object(main, "BRAIN", brain), \
                mock.patch.object(main, "ask_dsh", side_effect=fake_ask), \
                mock.patch.object(main, "send_group", side_effect=fake_send), \
                mock.patch.object(main, "_typing_delay", return_value=0), \
                mock.patch.object(main, "KNOWLEDGE", None), \
                mock.patch.dict(main.LAST_DECISION_OUTCOME, {}, clear=True):
            await main.reply_group("g", "addressed", "甲", msg_id="m1")
        return brain.calls, sent

    async def test_skip_does_not_call_local_fallback(self):
        brain = _FakeBrain()
        calls, sent = await self._run("skip", brain)
        self.assertEqual(calls, [])
        self.assertEqual(sent, [])

    async def test_empty_does_not_call_local_fallback(self):
        brain = _FakeBrain()
        calls, sent = await self._run("empty", brain)
        self.assertEqual(calls, [])
        self.assertEqual(sent, [])

    async def test_real_error_does_call_local_fallback(self):
        brain = _FakeBrain()
        calls, sent = await self._run("error", brain)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
