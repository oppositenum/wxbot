"""原生直发通道的线路协议(core/direct_send_native.py)。

不依赖真的 .so:起一个假 unix socket 服务端,实现同一套帧格式,校验 Python 侧编解码。
"""
import os
import socket
import struct
import tempfile
import threading
import unittest

from core import direct_send_native as n


class FakeServer:
    """按 wxdirect.c 的协议回应:记录收到的请求,按预设返回。"""

    def __init__(self, path):
        self.path = path
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(1)
        self.requests = []
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _recvn(self, c, k):
        b = b""
        while len(b) < k:
            r = c.recv(k - len(b))
            if not r:
                return None
            b += r
        return b

    def _run(self):
        c, _ = self.srv.accept()
        while True:
            h = self._recvn(c, 4)
            if not h:
                break
            (ln,) = struct.unpack(">I", h)
            body = self._recvn(c, ln)
            self.requests.append(body)
            op = body[0]
            if op == n.OP_READY:
                resp = bytes([0, 1, 1, 1, 1, 1]) + _s(b"4.1.13 aarch64") + _s(b"abc123")
            elif op == n.OP_POLL:
                resp = bytes([0]) + struct.pack(">IQQQQQ", 9, 1, 0x1, 0x1, 0, 0)
            elif op in (n.OP_SEND, n.OP_IMAGE, n.OP_VIDEO, n.OP_FILE, n.OP_VOICE, n.OP_REVOKE):
                resp = bytes([0]) + struct.pack(">Q", 7)
            else:
                resp = bytes([1]) + _s(b"bad_op")
            c.sendall(struct.pack(">I", len(resp)) + resp)
        c.close()

    def close(self):
        self.srv.close()


def _s(b):
    return struct.pack(">I", len(b)) + b


class NativeProtocol(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "s.sock")
        self.srv = FakeServer(self.path)
        self.ex = n.NativeExports(self.path)
        self.addCleanup(self.srv.close)

    def test_ready(self):
        info = self.ex.ready()
        self.assertEqual(info["logged_in"], True)
        self.assertEqual(info["profile"], "4.1.13 aarch64")
        self.assertEqual(info["sha256"], "abc123")
        self.assertTrue(info["revoke"] and info["voice"] and info["quote"] and info["at"])

    def test_send_frame_has_fields(self):
        r = self.ex.send("wxid_a", "你好", {"at": ["wxid_b", "wxid_c"],
                                           "quote": {"localId": 5, "createTime": 99, "name": "甲"}})
        self.assertEqual(r, {"ok": True, "calls": 7})
        body = self.srv.requests[-1]
        self.assertEqual(body[0], n.OP_SEND)
        off = 1
        to, off = _rd(body, off); ct, off = _rd(body, off)
        (nat,) = struct.unpack(">I", body[off:off + 4]); off += 4
        self.assertEqual((to, ct, nat), ("wxid_a", "你好", 2))
        w1, off = _rd(body, off); w2, off = _rd(body, off)
        self.assertEqual([w1, w2], ["wxid_b", "wxid_c"])
        self.assertEqual(body[off], 1); off += 1          # has_quote
        qn, off = _rd(body, off)
        ql, qc = struct.unpack(">QQ", body[off:off + 16])
        self.assertEqual((qn, ql, qc), ("甲", 5, 99))

    def test_media_and_revoke_and_poll(self):
        self.assertEqual(self.ex.send_image("wxid_a", "/p.png", 123)["calls"], 7)
        self.assertEqual(self.srv.requests[-1][0], n.OP_IMAGE)
        self.assertEqual(self.ex.send_voice("wxid_a", "/v.silk", 3000)["ok"], True)
        self.assertEqual(self.srv.requests[-1][0], n.OP_VOICE)
        self.assertEqual(self.ex.revoke({"chat": "g@chatroom", "localId": 9, "createTime": 1})["ok"], True)
        rev = self.srv.requests[-1]
        self.assertEqual(rev[0], n.OP_REVOKE)
        chat, off = _rd(rev, 1)
        self.assertEqual(chat, "g@chatroom")
        p = self.ex.poll()
        self.assertEqual(p["step"], 9)
        self.assertEqual(p["raw"][0], "1")


def _rd(b, off):
    (ln,) = struct.unpack(">I", b[off:off + 4])
    off += 4
    return b[off:off + ln].decode(), off + ln


if __name__ == "__main__":
    unittest.main()
