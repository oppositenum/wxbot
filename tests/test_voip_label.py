"""通话记录(type 50)显示成可读文字,不再是「[消息]」。"""
import unittest

from core import messages

XML = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg><![CDATA[{}]]></msg>\n'
       '<room_type>{}</room_type>\n<red_dot>false</red_dot></VoIPBubbleMsg></voipmsg>')


class VoipLabel(unittest.TestCase):
    def test_call_records(self):
        self.assertEqual(messages._media_placeholder("50", XML.format("通话时长 00:39", 1)), "[语音通话] 通话时长 00:39")
        self.assertEqual(messages._media_placeholder("50", XML.format("未应答", 1)), "[语音通话] 未应答")
        self.assertEqual(messages._media_placeholder("50", XML.format("已取消", 0)), "[通话] 已取消")
        self.assertEqual(messages._media_placeholder("50", "<voipmsg></voipmsg>"), "[通话]")
        self.assertEqual(messages.TYPE_NAMES[50], "通话")


if __name__ == "__main__":
    unittest.main()
