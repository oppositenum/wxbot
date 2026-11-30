#!/usr/bin/env python3
"""wxdirect .so 的测试/调试客户端。独立于项目,直接连 socket 发一条命令。

用法:
  python3 wxclient.py ready
  python3 wxclient.py send <chat> <content>
  python3 wxclient.py poll
"""
import socket
import struct
import sys
import time

SOCK = "/tmp/wxdirect.sock"


def _s(b):
    return struct.pack(">I", len(b)) + b


def call(payload):
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.connect(SOCK)
    c.sendall(struct.pack(">I", len(payload)) + payload)
    (n,) = struct.unpack(">I", _recv(c, 4))
    data = _recv(c, n)
    c.close()
    return data


def _recv(c, n):
    b = b""
    while len(b) < n:
        r = c.recv(n - len(b))
        if not r:
            raise IOError("closed")
        b += r
    return b


def ready():
    d = call(bytes([1]))
    assert d[0] == 0, d
    li, rv, vo, qu, at = d[1:6]
    off = 6
    (pl,) = struct.unpack(">I", d[off:off + 4]); off += 4
    prof = d[off:off + pl].decode()
    print(f"logged_in={li} revoke={rv} voice={vo} quote={qu} at={at} profile={prof}")


def send(chat, content):
    b = bytes([2]) + _s(chat.encode()) + _s(content.encode()) + struct.pack(">I", 0) + bytes([0])
    d = call(b)
    if d[0] != 0:
        (cl,) = struct.unpack(">I", d[1:5])
        print("ERR", d[5:5 + cl].decode()); return
    (calls,) = struct.unpack(">Q", d[1:9])
    print("submitted, calls=", calls)
    for _ in range(80):
        p = call(bytes([8]))
        assert p[0] == 0
        step, calls2, result = struct.unpack(">IQQ", p[1:21])
        if step:
            print(f"step={step} calls={calls2} result={result:x}")
            return
        time.sleep(0.1)
    print("timeout, no step")


def poll():
    p = call(bytes([8]))
    step, calls, result, r0, r1, r2 = struct.unpack(">IQQQQQ", p[1:45])
    print(f"step={step} calls={calls} result={result:x} raw={r0:x},{r1:x},{r2:x}")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        print(__doc__); sys.exit(1)
    if a[0] == "ready":
        ready()
    elif a[0] == "send":
        send(a[1], a[2])
    elif a[0] == "poll":
        poll()
