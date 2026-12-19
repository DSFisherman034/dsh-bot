"""读图参考图的回归测试：不调模型、不碰数据库。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import media  # noqa: E402


class VisionReferenceTest(unittest.TestCase):
    def test_reference_note_names_character_and_variants(self):
        note = media.ANALYZE_REFERENCE_NOTE
        self.assertIn("大肥鱼", note)
        self.assertIn("只用来认人", note)
        self.assertIn("第二张图才是要描述的图", note)
        self.assertIn("青铜色", note)
        self.assertIn("绿头发", note)
        self.assertIn("换装", note)
        self.assertIn("蓝发少女", note)
        self.assertIn("女仆装角色", note)
        self.assertIn("鱼尾少女", note)
        self.assertIn("不要用", note)

    def test_content_without_reference_has_only_the_target(self):
        content = media.analyze_content(
            "prompt", ("image/jpeg", b"TARGET"))
        self.assertEqual(content[0], {"type": "text", "text": "prompt"})
        self.assertEqual(len(content), 2)
        self.assertIn("VEFSR0VU", content[1]["image_url"]["url"])

    def test_content_with_reference_puts_reference_before_target(self):
        content = media.analyze_content(
            "prompt", ("image/jpeg", b"TARGET"),
            ("image/jpeg", b"REFERENCE"))
        self.assertEqual(len(content), 3)
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("UkVGRVJFTkNF", content[1]["image_url"]["url"])
        self.assertIn("VEFSR0VU", content[2]["image_url"]["url"])
        self.assertNotEqual(content[1]["image_url"]["url"],
                            content[2]["image_url"]["url"])

    def test_default_reference_exists_and_is_small(self):
        ref = media.DEFAULT_REFERENCE
        self.assertTrue(ref.exists(), f"缺少参考图：{ref}")
        self.assertLess(ref.stat().st_size, 100 * 1024)
        self.assertLessEqual(max(media._dims(ref.read_bytes()) or (9999, 9999)),
                             media.REFERENCE_EDGE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
