"""原生直发通道:连微信进程里 LD_PRELOAD 的 libwxdirect.so 开的本地 socket。

替代 Frida 运行时注入——不 ptrace、不往微信注入 agent,因此不留 frida/gum 指纹
(两个号先后被微信判「外挂」的主因)。.so 源码 docker/wxdirect/wxdirect.c。

对外给 core/direct_send.py 一个和 Frida rpc.exports 同形的对象(NativeExports),
方法名、返回结构都对齐,直发其余逻辑(找消息、暂存图片、解析 @ 等)原样复用。
"""
import os
import socket
import struct
import threading

SOCK_PATH = os.environ.get("WXDIRECT_SOCK", "/tmp/wxdirect.sock")

OP_READY, OP_SEND, OP_IMAGE, OP_VIDEO, OP_FILE, OP_VOICE, OP_REVOKE, OP_POLL = 1, 2, 3, 4, 5, 6, 7, 8
OP_PIN = 9
OP_FORWARD = 10
OP_DLVIDEO = 11


class NativeError(Exception):
    pass


def _lp(b):
    return struct.pack(">I", len(b)) + b


def _str(s):
    b = s.encode("utf-8") if isinstance(s, str) else bytes(s)
    return struct.pack(">I", len(b)) + b


class NativeExports:
    """一条持久连接;core/direct_send.py 的 _dispatch 在 _lock 内单线程使用。"""

    def __init__(self, path=SOCK_PATH):
        self.path = path
        self.sock = None
        self.lock = threading.Lock()

    def _conn(self):
        if self.sock is None:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(15)
            s.connect(self.path)
            self.sock = s
        return self.sock

    def _drop(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _recvn(self, n):
        b = b""
        while len(b) < n:
            r = self.sock.recv(n - len(b))
            if not r:
                raise NativeError("socket closed")
            b += r
        return b

    def _call(self, payload):
        with self.lock:
            try:
                s = self._conn()
                s.sendall(struct.pack(">I", len(payload)) + payload)
                (n,) = struct.unpack(">I", self._recvn(4))
                return self._recvn(n)
            except (OSError, NativeError):
                self._drop()
                raise

    # ---- 和 Frida rpc.exports 对齐的接口 ----
    def ready(self):
        d = self._call(bytes([OP_READY]))
        if d[0] != 0:
            return {"attached": False, "logged_in": False}
        li, rv, vo, qu, at = d[1:6]
        off = 6
        prof, off = _rd_str(d, off)
        sha, off = _rd_str(d, off)
        return {"attached": True, "logged_in": bool(li), "profile": prof, "sha256": sha,
                "revoke": bool(rv), "voice": bool(vo), "quote": bool(qu), "at": bool(at)}

    def _send_reply(self, d):
        if d[0] != 0:
            code, _ = _rd_str(d, 1)
            return {"ok": False, "error": code}
        (calls,) = struct.unpack(">Q", d[1:9])
        return {"ok": True, "calls": calls}

    def send(self, to, content, opts=None):
        opts = opts or {}
        at = list(opts.get("at") or [])
        body = bytes([OP_SEND]) + _str(to) + _str(content) + struct.pack(">I", len(at))
        for w in at:
            body += _str(w)
        q = opts.get("quote")
        if q:
            body += bytes([1]) + _str(q.get("name") or "") + struct.pack(">Q", int(q["localId"])) \
                + struct.pack(">Q", int(q["createTime"]))
        else:
            body += bytes([0])
        return self._send_reply(self._call(body))

    def _media(self, op, to, path, size):
        return self._send_reply(self._call(bytes([op]) + _str(to) + _str(path) + struct.pack(">Q", int(size))))

    def send_image(self, to, path, size):
        return self._media(OP_IMAGE, to, path, size)

    def send_video(self, to, path, size):
        return self._media(OP_VIDEO, to, path, size)

    def send_file(self, to, path, size):
        return self._media(OP_FILE, to, path, size)

    def send_voice(self, to, silk_path, ms):
        return self._send_reply(self._call(bytes([OP_VOICE]) + _str(to) + _str(silk_path)
                                           + struct.pack(">I", int(ms))))

    def revoke(self, r):
        body = bytes([OP_REVOKE]) + _str(r["chat"]) + struct.pack(">Q", int(r["localId"])) \
            + struct.pack(">Q", int(r["createTime"]))
        return self._send_reply(self._call(body))

    def set_top(self, chat, on):
        """会话置顶/取消置顶(同步到微信账号,和界面右键「置顶」同一条内部路径)。"""
        return self._send_reply(self._call(bytes([OP_PIN]) + _str(chat) + bytes([1 if on else 0])))

    def forward_merged(self, to, chat, refs):
        """合并转发:chat 里的若干条消息 [(local_id, create_time)] → to,和界面「多选→合并转发」同一条内部路径。"""
        body = bytes([OP_FORWARD]) + _str(to) + _str(chat) + struct.pack(">I", len(refs))
        for lid, ct in refs:
            body += struct.pack(">QQ", int(lid), int(ct))
        return self._send_reply(self._call(body))

    def download_video(self, task_id, url, aeskey, path, total):
        """让微信自己的 CDN 核心(mars::cdn StartC2CDownload)把一条视频下载到 path(明文 mp4)。"""
        body = bytes([OP_DLVIDEO]) + _str(task_id) + _str(url) + _str(aeskey) + _str(path) \
            + struct.pack(">Q", int(total))
        return self._send_reply(self._call(body))

    def poll(self):
        d = self._call(bytes([OP_POLL]))
        step, calls, result, r0, r1, r2 = struct.unpack(">IQQQQQ", d[1:45])
        return {"step": step, "calls": calls, "result": result,
                "raw": ["%x" % r0, "%x" % r1, "%x" % r2]}


def _rd_str(d, off):
    (n,) = struct.unpack(">I", d[off:off + 4])
    off += 4
    return d[off:off + n].decode("utf-8", "replace"), off + n


def available(path=SOCK_PATH):
    return os.path.exists(path)


def probe(path=SOCK_PATH):
    """连一下 socket 取 ready(),失败返回 None。用于确认 .so 已就绪且版本匹配。"""
    try:
        ex = NativeExports(path)
        info = ex.ready()
        ex._drop()
        return info if info.get("attached") else None
    except (OSError, NativeError, struct.error):
        return None
