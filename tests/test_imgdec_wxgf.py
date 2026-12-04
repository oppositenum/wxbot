"""wxgf(微信自家 HEVC 图片容器)→ PNG。之前这类图一律解不开,控制台显示不出来。"""
import subprocess
import unittest
from unittest.mock import patch

from core import imgdec

PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png-body"
HDR = b"wxgf\x13\x00\x02\x03" + b"\x00" * 30          # 头里没有起始码
WXGF = HDR + b"\x00\x00\x00\x01\x40\x01\x0c\x01" + b"payload"


class Done:
    def __init__(self, rc=0, out=PNG):
        self.returncode, self.stdout, self.stderr = rc, out, b""


class Wxgf(unittest.TestCase):
    def setUp(self):
        imgdec._wxgf_cache.clear()

    def test_converts_via_ffmpeg_from_first_hevc_start_code(self):
        with patch("subprocess.run", return_value=Done()) as run:
            self.assertEqual(imgdec.wxgf_to_png(WXGF), PNG)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "ffmpeg")
        self.assertIn("hevc", argv)
        # 只把起始码之后的载荷交给解码器,wxgf 自己的头不送
        self.assertTrue(run.call_args.kwargs["input"].startswith(b"\x00\x00\x00\x01\x40\x01"))
        self.assertNotIn(b"wxgf", run.call_args.kwargs["input"])

    def test_not_wxgf_is_left_alone(self):
        with patch("subprocess.run") as run:
            self.assertIsNone(imgdec.wxgf_to_png(b"\xff\xd8\xff\xe0jpeg"))
            self.assertIsNone(imgdec.wxgf_to_png(b""))
        run.assert_not_called()

    def test_failure_returns_none_and_is_cached(self):
        with patch("subprocess.run", return_value=Done(rc=1, out=b"")) as run:
            self.assertIsNone(imgdec.wxgf_to_png(WXGF))
            self.assertIsNone(imgdec.wxgf_to_png(WXGF))      # 坏文件不重复起 ffmpeg
        self.assertEqual(run.call_count, 1)

    def test_success_is_cached(self):
        with patch("subprocess.run", return_value=Done()) as run:
            imgdec.wxgf_to_png(WXGF)
            imgdec.wxgf_to_png(WXGF)
        self.assertEqual(run.call_count, 1)

    def test_no_ffmpeg_or_timeout_does_not_raise(self):
        for exc in (FileNotFoundError("ffmpeg"), subprocess.TimeoutExpired("ffmpeg", 20)):
            imgdec._wxgf_cache.clear()
            with patch("subprocess.run", side_effect=exc):
                self.assertIsNone(imgdec.wxgf_to_png(WXGF))

    def test_no_start_code_is_not_decodable(self):
        with patch("subprocess.run") as run:
            self.assertIsNone(imgdec.wxgf_to_png(b"wxgf" + b"\x01" * 40))
        run.assert_not_called()

    def test_cache_is_bounded(self):
        with patch("subprocess.run", return_value=Done()):
            for i in range(imgdec._WXGF_CACHE_MAX + 10):
                imgdec.wxgf_to_png(WXGF + bytes([i]))
        self.assertLessEqual(len(imgdec._wxgf_cache), imgdec._WXGF_CACHE_MAX)


if __name__ == "__main__":
    unittest.main()
