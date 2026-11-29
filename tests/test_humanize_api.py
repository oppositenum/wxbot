"""后台可配置防风控/拟人化参数:/api/bot/humanize。"""
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from core import humanize


class HumanizeApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        acct = os.path.join(self.tmp.name, "offline-test")
        os.makedirs(acct)
        for p in (patch.dict(os.environ, {"WXBOT_UI_AUTH": "1", "WXBOT_UI_USER": "u", "WXBOT_UI_PASSWORD": "p",
                                          "WXBOT_SECRET": "s"}),
                  patch("config.ACCOUNTS_DIR", self.tmp.name), patch("config.wxid", return_value="offline-test"),
                  patch("config.account_dir", return_value=acct)):
            p.start(); self.addCleanup(p.stop)
        self.addCleanup(humanize._reset_for_test)
        import server
        self.c = server.app.test_client()
        with self.c.session_transaction() as s:
            s["ui_auth"] = True
            s["ui_seen"] = time.time()

    def test_defaults_save_validate_reset(self):
        d = self.c.get("/api/bot/humanize").get_json()
        self.assertEqual(d["values"]["pace_other_min"], 20.0)
        self.assertNotIn("night_drop_prob", d["values"])                     # 没用到的参数不开放
        r = self.c.post("/api/bot/humanize", json={"values": {"pace_other_min": 30, "pace_other_max": 60, "cap": 8}})
        self.assertTrue(r.get_json()["ok"], r.get_json())
        self.assertEqual(humanize._cfg["pace_other_min"], 30.0)               # 立刻生效
        import server
        self.assertEqual(server.botmod.load_rules()["humanize"], {"pace_other_min": 30.0, "pace_other_max": 60.0,
                                                                   "cap": 8.0})   # 只存和默认不同的
        bad = self.c.post("/api/bot/humanize", json={"values": {"pace_other_min": 99, "pace_other_max": 10}})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("不能大于", bad.get_json()["error"])
        bad = self.c.post("/api/bot/humanize", json={"values": {"jitter": 5}})
        self.assertEqual(bad.status_code, 400)
        r = self.c.post("/api/bot/humanize", json={"reset": True}).get_json()
        self.assertEqual(r["values"]["pace_other_min"], 20.0)
        self.assertEqual(server.botmod.load_rules().get("humanize"), {})


if __name__ == "__main__":
    unittest.main()
