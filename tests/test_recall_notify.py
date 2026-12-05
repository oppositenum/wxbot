import os, tempfile, time, unittest, unittest.mock
import config
from core import recall_notify as rn


def row(sid, **kw):
    d = {"server_id": sid, "revoke": True, "is_self": False, "create_time": int(time.time()) - 30,
         "content": '"小明" 撤回了一条消息', "sender": "wxid_x", "sender_name": "小明",
         "revoke_original": "我看错了"}
    d.update(kw); return d


class Notice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.p = unittest.mock.patch.object(config, "WORK_DIR", self.tmp); self.p.start()
        self.sent = []
        self.s = unittest.mock.patch.object(rn, "_send_text", side_effect=self.sent.append); self.s.start()
        self.n = unittest.mock.patch.object(rn, "_chat_name", side_effect=lambda c: "测试群" if c.endswith("@chatroom") else "阿花"); self.n.start()
    def tearDown(self):
        for x in (self.p, self.s, self.n): x.stop()

    def test_group_notice_has_group_sender_content(self):
        rn.process("g1@chatroom", [row(1)])
        t = self.sent[0]
        self.assertIn("群：测试群", t); self.assertIn("撤回人：小明", t); self.assertIn("撤回内容：我看错了", t)

    def test_private_notice(self):
        rn.process("wxid_a", [row(2, sender_name="wxid_a")], )
        self.assertIn("会话：阿花（私聊）", self.sent[0]); self.assertIn("撤回人：阿花", self.sent[0])

    def test_dedup_across_calls_and_restart(self):
        rn.process("wxid_a", [row(3)]); rn.process("wxid_a", [row(3)])
        self.assertEqual(len(self.sent), 1)

    def test_skips_self_old_and_non_revoke(self):
        old = row(4, create_time=int(time.time()) - 5000)
        rn.process("wxid_a", [row(5, is_self=True), row(6, content="你撤回了一条消息"), old, {"server_id": 7, "content": "hi"}])
        self.assertEqual(self.sent, [])

    def test_missing_original_is_said_honestly(self):
        rn.process("wxid_a", [row(8, revoke_original=None)])
        self.assertIn("没能拿到原内容", self.sent[0])

    def test_failed_send_retried_not_marked_done(self):
        with unittest.mock.patch.object(rn, "_send_text", side_effect=RuntimeError("x")):
            rn.process("wxid_a", [row(9)])
        rn.process("wxid_a", [row(9)])
        self.assertEqual(len(self.sent), 1)

    def test_switch_default_off(self):
        self.assertFalse(rn.enabled({})); self.assertTrue(rn.enabled({"recall_notify": {"enabled": True}}))


if __name__ == "__main__":
    unittest.main()
