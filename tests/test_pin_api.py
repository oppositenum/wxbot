"""后台会话置顶:优先直发同步微信;直发不可用时退回本地覆盖;直发成功的覆盖只短期有效。"""
import json
import os
import tempfile
import time
import unittest
import unittest.mock

import config
import server
from core import direct_send


class PinApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.p = unittest.mock.patch.object(config, "WORK_DIR", self.tmp)
        self.p.start()
        server._ui_auth_enabled = lambda: False
        self.c = server.app.test_client()

    def tearDown(self):
        self.p.stop()

    def test_direct_ok_marks_synced(self):
        with unittest.mock.patch.object(direct_send, "set_top") as st:
            r = self.c.post("/api/session/pin", json={"username": "wxid_a", "pinned": True}).get_json()
        st.assert_called_once_with("wxid_a", True, source="console")
        self.assertTrue(r["ok"] and r["synced"])
        ov = server._pin_overrides()
        self.assertEqual(ov["wxid_a"]["v"], True)
        self.assertTrue(ov["wxid_a"]["direct"])

    def test_direct_failure_falls_back_to_local(self):
        with unittest.mock.patch.object(direct_send, "set_top", side_effect=direct_send.DirectSendError("pin_unsupported", "x")):
            r = self.c.post("/api/session/pin", json={"username": "wxid_b", "pinned": False}).get_json()
        self.assertTrue(r["ok"] and not r["synced"])
        self.assertEqual(server._pin_overrides()["wxid_b"]["v"], False)

    def test_synced_override_expires_but_local_stays(self):
        old = time.time() - server._PIN_DIRECT_TTL - 5
        with open(os.path.join(self.tmp, "pin_overrides.json"), "w") as f:
            json.dump({"u1": {"v": True, "t": old, "direct": True},
                       "u2": {"v": True, "t": old, "direct": False},
                       "u3": True}, f)
        ov = server._pin_overrides()
        self.assertNotIn("u1", ov)
        self.assertIn("u2", ov)
        self.assertEqual(ov["u3"]["v"], True)

    def test_rejects_virtual_usernames(self):
        r = self.c.post("/api/session/pin", json={"username": "__subscriptions__", "pinned": True})
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
