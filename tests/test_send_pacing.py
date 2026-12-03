"""防风控:自动发送间隔、语音条触发比例。"""
import unittest
from unittest.mock import patch

from core import humanize, voice_reply


class Pacing(unittest.TestCase):
    def setUp(self):
        humanize._reset_for_test()
        humanize.enable_pacing(True)
        self.addCleanup(humanize.enable_pacing, False)
        self.clock = [1000.0]
        self.slept = []

    def pace(self, chat):
        def sleep(s):
            self.slept.append(round(s, 2)); self.clock[0] += s
        return humanize.pace(chat, sleep=sleep, now=lambda: self.clock[0], rnd=lambda lo, hi: lo)

    def test_spreads_sends_to_different_people(self):
        self.assertEqual(self.pace("a"), 0.0)                 # 第一条不等
        self.assertEqual(self.pace("b"), 20.0)                # 换人:至少 20 秒
        self.clock[0] += 1
        self.assertEqual(self.pace("b"), 1.0)                 # 同一个人连发:2 秒,已过 1 秒补 1 秒
        self.clock[0] += 60
        self.assertEqual(self.pace("c"), 0.0)                 # 隔得够久不用等

    def test_off_by_default_outside_server(self):
        humanize.enable_pacing(False)
        self.assertEqual(self.pace("a"), 0.0)
        self.assertEqual(self.pace("b"), 0.0)
        self.assertEqual(self.slept, [])

    def test_configurable_from_rules(self):
        # 新行为:总开关 enabled 打开后,pace 才按配置生效
        humanize.configure({"humanize": {"enabled": True, "pace_other_min": 5, "pace_other_max": 5}})
        self.addCleanup(humanize._reset_for_test)
        self.pace("a")
        self.assertEqual(self.pace("b"), 5.0)

    def test_disabled_by_default_no_pacing(self):
        humanize.configure({"humanize": {"pace_other_min": 5, "pace_other_max": 5}})   # 没 enabled
        self.addCleanup(humanize._reset_for_test)
        self.pace("a")
        self.assertEqual(self.pace("b"), 0.0)   # 默认不限速


class VoiceRate(unittest.TestCase):
    def cfg(self, **kw):
        base = dict(voice_reply.DEFAULTS, enabled=True, mode="always")
        base.update(kw)
        return patch.multiple(voice_reply, active=lambda chat: True, chat_cfg=lambda chat: base)

    def test_always_mode_only_half_the_time(self):
        with self.cfg():
            self.assertEqual(voice_reply.decide("c", "在吗", "好呀", rnd=lambda: 0.3), (True, "always"))
            self.assertEqual(voice_reply.decide("c", "在吗", "好呀", rnd=lambda: 0.7), (False, "rate_skip"))

    def test_explicit_request_not_discounted(self):
        with self.cfg():
            self.assertEqual(voice_reply.decide("c", "发语音给我", "好呀", rnd=lambda: 0.99)[0], True)

    def test_rate_validation_and_default(self):
        self.assertEqual(voice_reply.DEFAULTS["rate"], 0.5)
        self.assertEqual(voice_reply._clean({"rate": 0.2})["rate"], 0.2)
        with self.assertRaises(ValueError):
            voice_reply._clean({"rate": 2})


if __name__ == "__main__":
    unittest.main()
