"""会话列表按微信的方式排:置顶在前(各自按最近消息时间倒序)。
置顶存在 contact.flag 第 11 位;公众号里只有「服务号」(extra_buffer 字段 13 == 1)带这一位才算置顶。"""
import sqlite3
import unittest
import unittest.mock

from core import messages


def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F; n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def pb(**fields):
    return b"".join(varint(int(k[1:]) << 3) + varint(v) for k, v in fields.items())


class Pinned(unittest.TestCase):
    def test_varint_field_parser(self):
        buf = pb(f3=2051, f13=1, f41=1385372752) + b"\x12\x03abc" + pb(f8=7)   # 中间夹一个字符串字段
        got = messages._pb_varint_fields(buf)
        self.assertEqual((got[3], got[13], got[41], got[8]), (2051, 1, 1385372752, 7))
        self.assertEqual(messages._pb_varint_fields(b""), {})
        self.assertEqual(messages._pb_varint_fields(b"\xff"), {})        # 截断不抛

    def _pins(self, rows):
        con = sqlite3.connect(":memory:")
        con.execute("create table contact(username text, flag int, extra_buffer blob)")
        con.executemany("insert into contact values (?,?,?)", rows)
        fake = unittest.mock.Mock(wraps=con); fake.close = lambda: None
        with unittest.mock.patch.object(messages.db, "connect", return_value=fake):
            return messages._pinned_set()

    def test_rule(self):
        pins = self._pins([
            ("wxid_friend", 2051, pb(f3=2051)),                 # 置顶的好友
            ("g@chatroom", 2050, b""),                          # 置顶的群
            ("gh_service", 2051, pb(f13=1)),                    # 置顶的服务号
            ("gh_subscription", 2051, pb(f13=0)),               # 订阅号带这一位 != 置顶
            ("gh_sub_nofield", 2051, b""),
            ("wxid_plain", 3, pb(f3=3)),                        # 没这一位
        ])
        self.assertEqual(pins, {"wxid_friend", "g@chatroom", "gh_service"})

    def test_no_contact_db_means_nothing_pinned(self):
        with unittest.mock.patch.object(messages.db, "connect", side_effect=RuntimeError):
            self.assertEqual(messages._pinned_set(), set())


if __name__ == "__main__":
    unittest.main()
