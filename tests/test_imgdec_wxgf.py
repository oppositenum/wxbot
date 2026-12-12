import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core import imgdec  # noqa: E402


class Wxgf(unittest.TestCase):
    def test_garbage_is_not_decoded(self):
        self.assertIsNone(imgdec.wxgf_to_jpeg(b"wxgf" + b"\x00" * 64))      # 没有 HEVC VPS

    def test_unknown_xor_key_returns_raw_wxgf_not_garbage(self):
        # wxgf 头 + AES 段合法但学不到 XOR 字节时,应原样返回(消费方会忽略),不能返回花屏图
        imgdec._XK.clear()
        old = imgdec._xor_key
        imgdec._xor_key = lambda: None
        try:
            from Crypto.Cipher import AES
            key = b"0123456789abcdef"
            plain = b"wxgf" + b"\x01" * 12
            pad = 16 - len(plain) % 16
            enc = AES.new(key, AES.MODE_ECB).encrypt(plain + bytes([pad]) * pad)
            dat = imgdec.SIG + len(plain).to_bytes(4, "little") + (8).to_bytes(4, "little") + b"\x00" + enc + b"\x00" * 8
            out = imgdec.decrypt_dat(dat, key)
            self.assertEqual(out[:4], b"wxgf")
        finally:
            imgdec._xor_key = old


if __name__ == "__main__":
    unittest.main()
