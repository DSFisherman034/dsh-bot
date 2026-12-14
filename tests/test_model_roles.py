"""模型角色与私聊上下文选择的回归测试：不调模型、不碰数据库。"""

import configparser
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402


class _FakeMemory:
    def __init__(self, groups, last=None, active=None):
        self.groups = groups
        self.last = last
        self.active = active or {g: 0 for g in groups}

    def known_groups(self):
        return list(self.groups)

    def last_group_of_author(self, author_openid):
        return self.last

    def last_activity(self, group):
        return self.active.get(group, 0)


class ModelRolesTest(unittest.TestCase):
    def test_chat_settings_default_official_deepseek(self):
        cfg = configparser.ConfigParser()
        cfg.read_dict({"dsh": {"api_key": "sk-test"}})
        base, key, model = main.chat_settings(cfg)
        self.assertEqual(base, "https://api.deepseek.com")
        self.assertEqual(key, "sk-test")
        self.assertEqual(model, "deepseek-flash")

    def test_chat_settings_can_be_overridden(self):
        cfg = configparser.ConfigParser()
        cfg.read_dict({
            "dsh": {"api_key": "sk-fallback"},
            "chat": {"base_url": "http://x/v1", "api_key": "sk-chat",
                     "model": "some-model"},
        })
        self.assertEqual(
            main.chat_settings(cfg),
            ("http://x/v1", "sk-chat", "some-model"),
        )

    def test_dm_prefers_the_group_the_person_last_spoke_in(self):
        fake = _FakeMemory(["g1", "g2"], last="g2",
                           active={"g1": time.time(), "g2": 1})
        with mock.patch.object(main, "MEMORY", fake):
            self.assertEqual(main.pick_dm_group("user"), "g2")

    def test_dm_falls_back_to_most_active_group(self):
        fake = _FakeMemory(["g1", "g2"], last=None,
                           active={"g1": 10, "g2": 20})
        with mock.patch.object(main, "MEMORY", fake):
            self.assertEqual(main.pick_dm_group("user"), "g2")

    def test_dm_without_groups(self):
        fake = _FakeMemory([], last=None)
        with mock.patch.object(main, "MEMORY", fake):
            self.assertIsNone(main.pick_dm_group("user"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
