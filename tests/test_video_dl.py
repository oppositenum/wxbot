import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core import video_dl  # noqa: E402

XML = ('<?xml version="1.0"?><msg><videomsg aeskey="97f800902e46a5e26e046a5fc9c2c747" '
       'cdnvideourl="305f0201" length="12" playlength="3" /></msg>')


class ParseXml(unittest.TestCase):
    def test_ok(self):
        i = video_dl.parse_video_xml(XML)
        self.assertEqual((i["url"], i["aeskey"], i["length"]), ("305f0201", "97f800902e46a5e26e046a5fc9c2c747", 12))

    def test_with_prefix_garbage(self):
        self.assertEqual(video_dl.parse_video_xml("wxid_x:\n" + XML)["length"], 12)

    def test_no_cdn(self):
        with self.assertRaises(video_dl.VideoDlError) as c:
            video_dl.parse_video_xml('<msg><videomsg length="1"/></msg>')
        self.assertEqual(c.exception.code, "no_cdn")

    def test_bad(self):
        for bad in ("", "<msg><img/></msg>", "<msg><videomsg"):
            with self.assertRaises(video_dl.VideoDlError):
                video_dl.parse_video_xml(bad)


class Download(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.calls = []

        class Ex:
            def download_video(s, tid, url, aes, path, total):
                outer.calls.append((tid, url, aes, total))
                with open(path, "wb") as f:   # 假装微信把 mp4 写到了指定路径
                    f.write(b"\x00\x00\x00\x18ftypmp42" + b"x" * 8)
                return {"ok": True, "calls": 1}
        outer = self
        self.ex = Ex()

    def _run(self, ex):
        row = {"local_type": 43, "create_time": 1796477871, "message_content": XML}
        patches = [
            mock.patch.object(video_dl, "TMP_DIR", os.path.join(self.tmp, "t")),
            mock.patch.object(video_dl, "_msg_row", return_value=row),
            mock.patch.object(video_dl.messages, "_decompress", side_effect=lambda v, ct: v),
            mock.patch.object(video_dl.media, "_video_base", return_value="a" * 32),
            mock.patch.object(video_dl.media, "_video_root", return_value=os.path.join(self.tmp, "video")),
            mock.patch.object(video_dl.media, "get_msg_video_path",
                              side_effect=lambda c, l: (None, "not-downloaded")),
            mock.patch("core.direct_send._exports", return_value=ex),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return video_dl.download("wxid_a", 1, timeout=5)

    def test_download_moves_to_video_dir(self):
        p = self._run(self.ex)
        self.assertTrue(p.endswith(os.path.join("2026-12", "a" * 32 + ".mp4")))
        self.assertTrue(os.path.isfile(p))
        tid, url, aes, total = self.calls[0]
        self.assertTrue(tid.startswith("wxid_a_1796477871_1_32_"))
        self.assertEqual((url, total), ("305f0201", 12))

    def test_unsupported_channel(self):
        with self.assertRaises(video_dl.VideoDlError) as c:
            self._run(object())
        self.assertEqual(c.exception.code, "unsupported")

    def test_download_never_lands(self):
        class Dead:
            def download_video(s, *a):
                return {"ok": True, "calls": 1}
        with mock.patch.object(video_dl.time, "sleep", lambda s: None):
            with mock.patch.object(video_dl.time, "time", side_effect=[0, 0, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10] + [99] * 50):
                with self.assertRaises(video_dl.VideoDlError) as c:
                    self._run(Dead())
        self.assertEqual(c.exception.code, "download_failed")


if __name__ == "__main__":
    unittest.main()
