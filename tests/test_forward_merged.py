"""合并转发:参数校验、只收文字消息、按时间排序后交给底层;接口返回结构。"""
import unittest
import unittest.mock

import server
from core import direct_send


class ForwardMerged(unittest.TestCase):
    def _fwd(self, info, ids, **kw):
        calls = []

        class Ex:
            def forward_merged(self, to, chat, refs):
                calls.append((to, chat, refs))
                return {"ok": True, "calls": 0}

        def fake_dispatch(row, call, wait=0):
            r = call(Ex())
            return dict(row, ok=r["ok"], message="已提交")

        with unittest.mock.patch.object(direct_send, "_lookup_text_messages",
                                        return_value=(sorted(ids), info)), \
                unittest.mock.patch.object(direct_send, "_dispatch", side_effect=fake_dispatch):
            out = direct_send.forward_merged("g@chatroom", "wxid_x", ids, **kw)
        return out, calls

    def test_sorted_by_time_and_passed(self):
        info = {5: (1, 200, 1), 3: (1, 100, 1), 4: (1, 100, 2)}
        out, calls = self._fwd(info, [5, 3, 4])
        self.assertTrue(out["ok"])
        self.assertEqual(calls[0], ("wxid_x", "g@chatroom", [(3, 100), (4, 100), (5, 200)]))

    def test_non_text_rejected(self):
        with self.assertRaises(direct_send.DirectSendError) as cm:
            self._fwd({1: (1, 10, 1), 2: (3, 11, 2)}, [1, 2])
        self.assertEqual(cm.exception.code, "not_text")

    def test_missing_rejected(self):
        with self.assertRaises(direct_send.DirectSendError) as cm:
            self._fwd({1: (1, 10, 1)}, [1, 2])
        self.assertEqual(cm.exception.code, "not_found")

    def test_empty_and_too_many(self):
        with self.assertRaises(direct_send.DirectSendError):
            direct_send.forward_merged("a", "b", [])
        with self.assertRaises(direct_send.DirectSendError) as cm:
            direct_send.forward_merged("a", "b", list(range(direct_send.FORWARD_MAX + 1)))
        self.assertEqual(cm.exception.code, "too_many")

    def test_unsupported_channel(self):
        class Ex:   # 没有 forward_merged 的通道(如 Frida)
            pass

        def fake_dispatch(row, call, wait=0):
            r = call(Ex())
            raise direct_send.DirectSendError(r["error"], "x")

        with unittest.mock.patch.object(direct_send, "_lookup_text_messages",
                                        return_value=([1], {1: (1, 10, 1)})), \
                unittest.mock.patch.object(direct_send, "_dispatch", side_effect=fake_dispatch):
            with self.assertRaises(direct_send.DirectSendError) as cm:
                direct_send.forward_merged("a", "b", [1])
        self.assertEqual(cm.exception.code, "forward_unsupported")


class ForwardApi(unittest.TestCase):
    def setUp(self):
        server._ui_auth_enabled = lambda: False
        self.c = server.app.test_client()

    def test_ok(self):
        with unittest.mock.patch.object(direct_send, "forward_merged", return_value={"message": "ok"}) as f:
            r = self.c.post("/api/session/forward", json={"chat": "a", "to": "b", "local_ids": [1, 2]}).get_json()
        f.assert_called_once_with("a", "b", [1, 2], source="console")
        self.assertTrue(r["ok"] and r["count"] == 2)

    def test_error_is_reported(self):
        err = direct_send.DirectSendError("not_text", "有 1 条不是文字消息")
        with unittest.mock.patch.object(direct_send, "forward_merged", side_effect=err):
            r = self.c.post("/api/session/forward", json={"chat": "a", "to": "b", "local_ids": [1]}).get_json()
        self.assertFalse(r["ok"])
        self.assertEqual(r["code"], "not_text")

    def test_bad_params(self):
        r = self.c.post("/api/session/forward", json={"chat": "a"})
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
