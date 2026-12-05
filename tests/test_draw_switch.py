"""会话级「允许画图」开关:关掉后即使说「画一个…」也不生图;默认开;和 Agent 开关无关。"""
import unittest
import unittest.mock

from core import bot


class DrawSwitch(unittest.TestCase):
    def _allowed(self, cfg):
        with unittest.mock.patch.object(bot.personalization, "get", return_value=cfg):
            return bot._draw_allowed("wxid_x")

    def test_default_on(self):
        self.assertTrue(self._allowed({}))
        self.assertTrue(self._allowed({"draw_enabled": True}))

    def test_off(self):
        self.assertFalse(self._allowed({"draw_enabled": False}))

    def test_independent_of_agent_switch(self):
        self.assertTrue(self._allowed({"agent_enabled": False}))                       # 关 Agent 不影响画图
        self.assertFalse(self._allowed({"agent_enabled": True, "draw_enabled": False}))  # 关画图不看 Agent

    def test_config_error_falls_back_to_allowed(self):
        with unittest.mock.patch.object(bot.personalization, "get", side_effect=RuntimeError):
            self.assertTrue(bot._draw_allowed("wxid_x"))

    def test_real_draw_requests_still_detected(self):
        for t in ("画一个漂亮的女孩", "画一只仓鼠", "发张图", "给我画个猫", "生成一张图", "发照片给我", "出图"):
            self.assertTrue(bot._wants_image(t), t)

    def test_ordinary_sentences_no_longer_trigger(self):
        for t in ("出门拍了很多漂亮的照片然后回来", "我发现这个问题的图纸不太对", "你出去玩吧，别发愁了"):
            self.assertFalse(bot._wants_image(t), t)


if __name__ == "__main__":
    unittest.main()
