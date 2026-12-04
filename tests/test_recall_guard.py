"""撤回防护:收到图/表情立刻拍快照;开了开关才为取图打开会话,且受控。"""
import time
import unittest
from unittest.mock import patch

from core import recall_guard as rg

CHAT = "wxid_peer"


def msg(lid, typ=3, age=5, self_=False):
    return {"local_id": lid, "type": typ, "create_time": time.time() - age, "is_self": self_}


class Guard(unittest.TestCase):
    def setUp(self):
        rg._seen.clear(); rg._last_fetch.clear()
        rg._stats.update(snap=0, opened=0, skipped_busy=0, errors=0, last=None)
        self.opened = []
        self.sessions = [{"username": CHAT, "last_timestamp": time.time()}]
        self.patches = [
            patch.object(rg, "_scope", return_value=[CHAT]),
            patch("core.messages.list_sessions", side_effect=lambda limit=60: self.sessions),
            patch.object(rg, "_can_touch_ui", return_value=True),
            patch.object(rg, "_body_missing", return_value=True),
            patch.object(rg, "_open_for_fetch", side_effect=lambda c: self.opened.append(c) or True),
        ]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)

    def run_tick(self, media, open_chat):
        with patch.object(rg, "_recent_media", return_value=media):
            rg._tick({"recall_guard": {"open_chat": open_chat}}, time.time() - 10)

    def test_snapshot_always_but_never_opens_when_switch_is_off(self):
        self.run_tick([msg(1), msg(2, 47)], open_chat=False)
        self.assertEqual(rg._stats["snap"], 2)
        self.assertEqual(self.opened, [])                      # 开关关着:绝不动窗口

    def test_opens_once_for_a_new_image_when_enabled(self):
        self.run_tick([msg(1)], open_chat=True)
        self.assertEqual(self.opened, [CHAT])
        self.assertEqual(rg._stats["opened"], 1)

    def test_same_message_is_not_processed_twice(self):
        self.run_tick([msg(1)], open_chat=True)
        self.run_tick([msg(1)], open_chat=True)
        self.assertEqual(self.opened, [CHAT])

    def test_gap_between_opens_of_the_same_chat(self):
        self.run_tick([msg(1)], open_chat=True)
        self.run_tick([msg(2)], open_chat=True)                # 新图,但 60 秒内刚开过
        self.assertEqual(self.opened, [CHAT])
        rg._last_fetch[CHAT] = time.time() - rg.FETCH_GAP - 1
        self.run_tick([msg(3)], open_chat=True)
        self.assertEqual(self.opened, [CHAT, CHAT])

    def test_stickers_and_own_images_never_trigger_an_open(self):
        self.run_tick([msg(1, 47), msg(2, 3, self_=True)], open_chat=True)
        self.assertEqual(self.opened, [])                       # 表情不用开窗口;自己发的图本地一定有

    def test_image_whose_body_is_already_on_disk_does_not_open(self):
        with patch.object(rg, "_body_missing", return_value=False):
            self.run_tick([msg(1)], open_chat=True)
        self.assertEqual(self.opened, [])

    def test_yields_when_ui_is_busy(self):
        with patch.object(rg, "_can_touch_ui", return_value=False):
            self.run_tick([msg(1)], open_chat=True)
        self.assertEqual(self.opened, [])
        self.assertEqual(rg._stats["skipped_busy"], 1)

    def test_idle_chat_without_new_messages_is_not_touched(self):
        self.sessions[0]["last_timestamp"] = time.time() - 3600
        with patch.object(rg, "_recent_media") as rm:
            rg._tick({"recall_guard": {"open_chat": True}}, time.time() - 10)
        rm.assert_not_called()

    def test_no_watch_list_means_hands_off(self):
        with patch.object(rg, "_scope", return_value=[]), patch.object(rg, "_recent_media") as rm:
            rg._tick({"recall_guard": {"open_chat": True}}, time.time() - 10)
        rm.assert_not_called()
        self.assertEqual(self.opened, [])

    def test_open_failure_is_counted_not_raised(self):
        with patch.object(rg, "_open_for_fetch", side_effect=RuntimeError("boom")):
            self.run_tick([msg(1)], open_chat=True)
        self.assertEqual(rg._stats["errors"], 1)


class BodyMissing(unittest.TestCase):
    def test_thumbnail_only_counts_as_missing(self):
        from core import imgdec
        m = {"local_id": 7}
        with patch.object(imgdec, "_effective_basehash", return_value="h"), \
                patch.object(imgdec, "_dat_paths", return_value=["/x/Img/h_t.dat"]):
            self.assertTrue(rg._body_missing("c", m))
        with patch.object(imgdec, "_effective_basehash", return_value="h"), \
                patch.object(imgdec, "_dat_paths", return_value=["/x/Img/h_t.dat", "/x/Img/h_b.dat"]):
            self.assertFalse(rg._body_missing("c", m))
        with patch.object(imgdec, "_effective_basehash", return_value="h"), \
                patch.object(imgdec, "_dat_paths", return_value=[]):
            self.assertTrue(rg._body_missing("c", m))


if __name__ == "__main__":
    unittest.main()
