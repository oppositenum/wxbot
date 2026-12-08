import unittest
from core import msgrich

PAT = '<msg><appmsg><title>我拍了拍 "美式吧"</title><type>62</type><patinfo><fromusername>a</fromusername><pattedusername>b</pattedusername><chatusername>c@chatroom</chatusername></patinfo></appmsg></msg>'
SYS = '''g@chatroom:
<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template type="tmpl_type_profile"><plain></plain>
<template><![CDATA["$username$"邀请"$names$"加入了群聊]]></template><link_list>
<link name="username"><memberlist><member><username>u1</username><nickname>甲</nickname></member></memberlist></link>
<link name="names"><memberlist><member><username>u2</username><nickname>乙</nickname></member><member><username>u3</username><nickname>丙</nickname></member></memberlist><separator>、</separator></link>
</link_list></content_template></sysmsgtemplate></sysmsg>'''
FINDER = '<msg><appmsg><title>x</title><type>51</type><finderFeed><nickname>某号</nickname><desc>好看的视频</desc><feedType>4</feedType><mediaList><media><videoPlayDuration>92</videoPlayDuration></media></mediaList></finderFeed></appmsg></msg>'
MERGED = '<msg><appmsg><title>群聊的聊天记录</title><type>19</type><recorditem><![CDATA[<recordinfo><desc>甲: hi</desc><datalist><dataitem datatype="1"><sourcename>甲</sourcename><datadesc>hi</datadesc></dataitem><dataitem datatype="2"><sourcename>乙</sourcename></dataitem></datalist></recordinfo>]]></recorditem></appmsg></msg>'
TRANSFER = '<msg><appmsg><title>微信转账</title><des>收到转账520.00元。如需收钱</des><type>2000</type><wcpayinfo><paysubtype>1</paysubtype><pay_memo>生日</pay_memo></wcpayinfo></appmsg></msg>'


class Rich(unittest.TestCase):
    def test_pat(self):
        r = msgrich.parse_pat(PAT)
        self.assertIn("拍了拍", r["text"]); self.assertEqual(r["meta"]["patted"], "b")

    def test_sys_template(self):
        r = msgrich.parse_sysmsg_template(SYS)
        self.assertEqual(r["text"], '"甲"邀请"乙、丙"加入了群聊')
        self.assertEqual(len(r["meta"]["members"]), 3)

    def test_finder(self):
        r = msgrich.parse_finder(FINDER)
        self.assertEqual(r["text"], "[视频号] 某号：好看的视频")
        self.assertEqual(r["meta"]["duration"], 92)

    def test_live_and_plain_link(self):
        live = '<msg><appmsg><type>63</type><finderLive><nickname>沃尔玛</nickname><desc>冬日保暖</desc><liveStatus>2</liveStatus></finderLive></appmsg></msg>'
        self.assertEqual(msgrich.parse_finder(live)["text"], "[视频号直播] 沃尔玛：冬日保暖（直播中）")
        sysx = '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template><template>邀请你，还有：$others$</template><link_list><link name="others" type="link_plain"><plain>甲、乙</plain></link></link_list></content_template></sysmsgtemplate></sysmsg>'
        self.assertEqual(msgrich.parse_sysmsg_template(sysx)["text"], "邀请你，还有：甲、乙")

    def test_merged(self):
        r = msgrich.parse_merged(MERGED)
        self.assertIn("共2条", r["text"]); self.assertEqual(r["meta"]["items"][1]["text"], "[图片]")

    def test_pay(self):
        self.assertEqual(msgrich.pay_text("transfer", {"amount": "520.00"}, TRANSFER), "[转账] ￥520.00（收到转账520.00元） 备注：生日")

    def test_junk(self):
        for f in (msgrich.parse_pat, msgrich.parse_sysmsg_template, msgrich.parse_finder, msgrich.parse_merged, msgrich.parse_store_emoji):
            self.assertIsNone(f("not xml"))


if __name__ == "__main__":
    unittest.main()
