"""撤回的图捞回:秒抢索引按「会话 md5 + 时间窗」找文件,优先清晰的。"""
import hashlib
import json
import os
import tempfile
import time
import unittest
import unittest.mock

from core import imgdec


class CaptureIndex(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.chat = "wxid_abc"
        self.md5 = hashlib.md5(self.chat.encode()).hexdigest()
        self.t0 = time.time()

    def _idx(self, rows):
        with open(os.path.join(self.d, ".index.jsonl"), "w") as f:
            for n, c, t in rows:
                open(os.path.join(self.d, n), "wb").write(n.encode())
                f.write(json.dumps({"n": n, "c": c, "t": t}) + "\n")

    def _run(self, **kw):
        with unittest.mock.patch.object(imgdec, "_capture_dir", return_value=self.d), \
             unittest.mock.patch.object(imgdec, "img_key", return_value=b"k"), \
             unittest.mock.patch.object(imgdec, "decrypt_dat", side_effect=lambda b, k: b), \
             unittest.mock.patch.object(imgdec, "_valid_img", return_value=True):
            return imgdec.capture_recent_for_chat(self.chat, self.t0, **kw)

    def test_prefers_clearer_and_same_chat_only(self):
        self._idx([("a_t.dat", self.md5, self.t0 - 5), ("a_b.dat", self.md5, self.t0 - 4),
                   ("z_b.dat", "other", self.t0 - 3)])
        img, thumb = self._run()
        self.assertEqual(img, b"a_b.dat")
        self.assertFalse(thumb)

    def test_thumb_flag_and_window(self):
        self._idx([("a_t.dat", self.md5, self.t0 - 2), ("old_b.dat", self.md5, self.t0 - 900)])
        img, thumb = self._run()
        self.assertEqual(img, b"a_t.dat")
        self.assertTrue(thumb)

    def test_none_when_empty(self):
        self._idx([("a_t.dat", self.md5, self.t0 - 900)])
        self.assertIsNone(self._run())


if __name__ == "__main__":
    unittest.main()
