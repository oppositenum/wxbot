"""业务词库(固定话术 FAQ):匹配、会话启用、归一化、回退、存储。"""
import os
import tempfile
import unittest
from unittest.mock import patch

from core import faq


class FaqTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(faq.config, "account_dir", return_value=self.tmp.name)
        p.start(); self.addCleanup(p.stop)

    def seed(self):
        return faq.save({
            "enabled_chats": ["wxid_cust", "1@chatroom"],
            "fallback": "text", "fallback_text": "稍等人工",
            "entries": [
                {"triggers": ["报价", "多少钱", "价格"], "answer": "标准版 100/年", "note": "价格"},
                {"triggers": ["退款"], "answer": "7 天内可退", "match": "exact"},
                {"triggers": ["价格表"], "answer": "完整价格表见官网", "note": "更具体"},
            ]})

    def test_save_cleans_and_requires_answer_and_triggers(self):
        d = faq.save({"entries": [
            {"triggers": ["a"], "answer": "x"},
            {"triggers": [], "answer": "无触发丢弃"},
            {"triggers": ["b"], "answer": ""},
        ]})
        self.assertEqual(len(d["entries"]), 1)
        self.assertTrue(d["entries"][0]["id"])

    def test_only_enabled_chats_match(self):
        self.seed()
        self.assertIsNone(faq.match("wxid_other", "报价多少"))        # 没启用的会话
        hit = faq.match("wxid_cust", "请问报价多少")
        self.assertEqual(hit["answer"], "标准版 100/年")

    def test_longest_trigger_wins(self):
        self.seed()
        hit = faq.match("wxid_cust", "有没有价格表看看")
        self.assertEqual(hit["answer"], "完整价格表见官网")          # 「价格表」比「价格」更长更具体

    def test_normalization_punct_fullwidth_case(self):
        faq.save({"enabled_chats": ["c"], "entries": [{"triggers": ["API 对接"], "answer": "见文档"}]})
        for q in ("你们的 api对接 怎么弄", "ＡＰＩ对接吗？", "a p i 对接"):
            pass
        self.assertEqual(faq.match("c", "你们的 api，对接 怎么弄")["answer"], "见文档")
        self.assertEqual(faq.match("c", "ＡＰＩ对接吗？")["answer"], "见文档")

    def test_exact_match_mode(self):
        self.seed()
        self.assertEqual(faq.match("wxid_cust", "退款")["answer"], "7 天内可退")
        self.assertIsNone(faq.match("wxid_cust", "我想问退款的事"))   # exact:整句不等不命中

    def test_no_match_returns_none_and_fallback_config(self):
        self.seed()
        self.assertIsNone(faq.match("wxid_cust", "今天天气不错"))
        self.assertEqual(faq.fallback(), ("text", "稍等人工"))

    def test_preview_ignores_chat_enablement(self):
        self.seed()
        self.assertEqual(faq.preview("多少钱啊")["answer"], "标准版 100/年")
        self.assertIsNone(faq.preview("无关的话"))

    def test_disabled_entry_skipped(self):
        d = faq.save({"enabled_chats": ["c"], "entries": [{"triggers": ["x"], "answer": "a", "enabled": False}]})
        self.assertFalse(d["entries"][0]["enabled"])
        self.assertIsNone(faq.match("c", "x"))


class FaqBotHook(unittest.TestCase):
    """命中词库时 reply_ai 直接发固定答案,不调用大模型。"""

    def test_reply_ai_uses_faq_before_llm(self):
        from core import bot
        sent = []
        with patch.object(faq, "load", return_value={"enabled_chats": ["wxid_c"], "fallback": "ai",
                                                     "entries": [{"id": "1", "enabled": True, "match": "contains",
                                                                  "triggers": ["报价"], "answer": "标准版 100/年"}]}), \
             patch("core.sender.preflight", return_value=None), \
             patch("core.sender.send_text", side_effect=lambda t, msg, **k: sent.append((t, msg)) or {"ok": True, "status": "submitted"}), \
             patch("core.bot.send_name_for", return_value="客户"), \
             patch("core.bot.send_ledger.stable_id", return_value="jid"), \
             patch.object(bot.sessions, "capture", return_value={"account": "me"}), \
             patch("core.bot._ai_reply", side_effect=AssertionError("命中词库不应调用大模型")):
            r = bot.do_action.__wrapped__(
                {"name": "r", "action": {"type": "reply_ai", "persona": "p"}},
                {"content": "你们报价多少", "local_id": 7, "is_self": False},
                "wxid_c", {}, lambda *a: None)
        self.assertTrue(r.get("ok"))
        self.assertEqual(sent[0][1], "标准版 100/年")


if __name__ == "__main__":
    unittest.main()


class FaqImage(unittest.TestCase):
    PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108020000009077053e"
                        "0000000c4944415408d763f8cfc0f01f0005000155a2b4e30000000049454e44ae426082")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(faq.config, "account_dir", return_value=self.tmp.name)
        p.start(); self.addCleanup(p.stop)

    def test_save_image_and_match_returns_path(self):
        name = faq.save_image(self.PNG)
        self.assertTrue(name.endswith(".png"))
        d = faq.save({"enabled_chats": ["c"], "entries": [
            {"triggers": ["户型图"], "answer": "见图", "image": name}]})
        self.assertEqual(d["entries"][0]["image"], name)
        hit = faq.match("c", "发个户型图看看")
        self.assertEqual(hit["answer"], "见图")
        self.assertTrue(hit["image"].endswith(name) and os.path.isfile(hit["image"]))

    def test_non_image_rejected(self):
        with self.assertRaises(ValueError):
            faq.save_image(b"not an image")

    def test_image_only_entry_allowed_and_unused_image_pruned(self):
        a = faq.save_image(self.PNG)
        b = faq.save_image(self.PNG)
        d = faq.save({"entries": [{"triggers": ["图"], "answer": "", "image": a}]})  # 只发图
        self.assertEqual(len(d["entries"]), 1)
        self.assertTrue(os.path.isfile(os.path.join(faq.media_dir(), a)))
        self.assertFalse(os.path.isfile(os.path.join(faq.media_dir(), b)))  # 没被引用 → 清掉
