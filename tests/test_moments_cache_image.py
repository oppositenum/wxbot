"""朋友圈大图:从微信磁盘缓存(V2 .dat:1KB AES 头 + 整段单字节 XOR)解出来。

4.1.13 起 CDN 上的朋友圈图是加密的、自己下载解不开,只能读微信自己解好存盘的缓存。
大图的 XOR 字节不能按「末字节 ^ 0xD9」推(文件末尾不一定是 FFD9),要试 256 个并用解码器确认。
"""
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from Crypto.Cipher import AES
from PIL import Image

from core import imgdec, moments_media as mm

KEY = "0123456789abcdef"


def make_v2(jpeg, xor_byte):
    aes = 1024
    head, rest = jpeg[:aes], jpeg[aes:]
    pad = 16 - aes % 16
    enc = AES.new(KEY.encode(), AES.MODE_ECB).encrypt(head + bytes([pad]) * pad)
    return (imgdec.SIG + aes.to_bytes(4, "little") + len(rest).to_bytes(4, "little") + b"\x01"
            + enc + bytes(b ^ xor_byte for b in rest))


def jpeg(w=320, h=480):
    im = Image.effect_noise((w, h), 60).convert("RGB")
    buf = io.BytesIO(); im.save(buf, "JPEG", quality=90)
    return buf.getvalue()


@unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg")
class CacheImage(unittest.TestCase):
    def test_decodes_when_tail_trick_fails(self):
        raw_jpeg = jpeg() + b"\x00\x00\x00\x00"          # 末尾不是 FFD9,聊天图那招推不出 XOR 字节
        raw = make_v2(raw_jpeg, 0x7a)
        out = mm._decode_cached(raw, KEY)
        self.assertEqual(out, raw_jpeg)

    def test_garbage_returns_none(self):
        self.assertIsNone(mm._decode_cached(b"not a dat", KEY))

    def _setup_cache(self, files):
        tmp = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, tmp, True)
        root = Path(tmp) / "cache"
        for i, data in enumerate(files):
            d = root / "2026-12" / "Sns" / "Img" / f"{i:02x}"; d.mkdir(parents=True)
            (d / f"f{i}").write_bytes(data)
        mm._cache_index.clear()
        return root

    def test_matches_by_dimensions_and_skips_ambiguous(self):
        a = jpeg(300, 500); b = jpeg(300, 500); c = jpeg(310, 400)
        root = self._setup_cache([make_v2(a, 0x11), make_v2(b, 0x22), make_v2(c, 0x33)])
        with mock.patch.object(mm, "_wechat_cache_root", return_value=root), \
                mock.patch.object(imgdec, "img_key", return_value=KEY):
            self.assertEqual(mm.from_wechat_cache({"w": 310, "h": 400})[0], c)      # 唯一 → 命中
            self.assertIsNone(mm.from_wechat_cache({"w": 300, "h": 500}))           # 同尺寸两张不同图 → 不猜
            self.assertEqual(mm.from_wechat_cache({"w": 309, "h": 401})[0], c)      # 宽高差 1 像素也认
            self.assertIsNone(mm.from_wechat_cache({"w": 1, "h": 1}))               # 没有 → None


if __name__ == "__main__":
    unittest.main()
