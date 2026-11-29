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


class TeamCard(unittest.TestCase):
    def test_security_notice_card_gets_body_from_digest(self):
        xml = ('<msg><appmsg appid="" sdkver="0"><title><![CDATA[微信安全提醒]]></title><des><![CDATA[]]></des>'
               '<type>5</type><url><![CDATA[]]></url><mmreader><category type="0" count="1"><name>微信团队</name>'
               '<item><title><![CDATA[微信安全提醒]]></title><url><![CDATA[https://weixin110.qq.com/x]]></url>'
               '<digest><![CDATA[该微信号因异常的使用行为…]]></digest></item></category></mmreader></appmsg></msg>')
        a = messages._parse_appmsg(xml)
        self.assertEqual(a["title"], "微信安全提醒")
        self.assertEqual(a["des"], "该微信号因异常的使用行为…")
        self.assertEqual(a["url"], "https://weixin110.qq.com/x")
        self.assertEqual(a["articles"][0]["digest"], "该微信号因异常的使用行为…")


class MediaLabelNoParrot(unittest.TestCase):
    def test_unread_media_renders_neutral_not_internal_instruction(self):
        from core import media_read
        for kind, want in (("语音", "[语音]"), ("图片", "[图片]"), ("视频封面", "[视频]")):
            r = media_read.Result("not_read", kind)
            self.assertEqual(r.label(), want)                       # 喂模型:中性标签
            self.assertIn("不得描述", r.context())                   # 内部提示文案保留但不进对话轮
        ok = media_read.Result("success", "语音", "你好呀")
        self.assertEqual(ok.label(), "[语音已解析：你好呀]")
