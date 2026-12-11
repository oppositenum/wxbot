import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "console"))
import uptime_tracker as U  # noqa: E402


def run(seq, step=20):
    s = U.Store(os.path.join(tempfile.mkdtemp(), "u.json"))
    t = 1000.0
    for st in seq:
        s.feed("a", st, t)
        t += step
    return s, t


class Uptime(unittest.TestCase):
    def test_stable_no_events(self):
        s, t = run(["online"] * 10)
        u = s.summary("a", t)
        self.assertEqual((u["drops"], u["relogins"]), (0, 0))
        self.assertGreater(u["streak_secs"], 150)

    def test_single_blip_ignored(self):
        s, _ = run(["online", "online", "need_enter", "online", "online"])
        self.assertEqual(s.summary("a")["drops"], 0)

    def test_hold_states_ignored(self):
        s, _ = run(["online", "starting", "starting", "error", "online"])
        self.assertEqual(s.summary("a")["drops"], 0)

    def test_drop_and_relogin(self):
        s, t = run(["online"] * 3 + ["need_enter"] * 4 + ["online"] * 3)
        u = s.summary("a", t)
        self.assertEqual((u["drops"], u["relogins"]), (1, 1))
        self.assertEqual(u["by_kind"]["login"], 1)
        self.assertEqual([e["type"] for e in s.events("a")], ["recover", "drop"])

    def test_restart_is_not_relogin(self):
        s, _ = run(["online"] * 3 + ["wechat_down"] * 3 + ["online"] * 2)
        u = s.summary("a")
        self.assertEqual((u["drops"], u["relogins"]), (1, 0))
        self.assertEqual(u["by_kind"]["process"], 1)

    def test_login_seen_during_down_counts(self):
        s, _ = run(["online"] * 2 + ["wechat_down"] * 2 + ["need_enter"] * 2 + ["online"] * 2)
        self.assertEqual(s.summary("a")["relogins"], 1)

    def test_gap_not_counted_and_persist(self):
        s, _ = run(["online"] * 3)
        s.feed("a", "online", 1000 + 60 + 99999)   # 控制台停了很久
        self.assertLess(s.summary("a")["up_secs"], 200)
        s.save()
        s2 = U.Store(s.path)
        self.assertEqual(s2.summary("a")["drops"], 0)

    def test_stopped_container_is_not_a_drop(self):
        s, t = run(["online"] * 3 + ["stopped"] * 4 + ["online"] * 3)
        u = s.summary("a", t)
        self.assertEqual((u["drops"], u["relogins"], u["stops"]), (0, 0, 1))
        self.assertEqual([e["type"] for e in s.events("a")], ["resume", "stop"])
        self.assertGreater(u["off_secs"], 0)
        self.assertEqual(u["down_secs"], 0)
        self.assertEqual(u["availability"], 1.0)      # 停机时段不拉低可用率

    def test_stopped_state_and_streak(self):
        s, _ = run(["online"] * 2 + ["stopped"] * 3)
        u = s.summary("a")
        self.assertEqual((u["state"], u["streak_secs"], u["drops"]), ("off", 0, 0))

    def test_start_then_login_page_is_relogin_not_drop(self):
        s, _ = run(["online"] * 2 + ["stopped"] * 3 + ["need_enter"] * 3 + ["online"] * 2)
        u = s.summary("a")
        self.assertEqual((u["drops"], u["relogins"], u["stops"]), (0, 1, 1))

    def test_migrates_old_container_drops(self):
        path = os.path.join(tempfile.mkdtemp(), "u.json")
        old = {"first": 0, "last": 100, "cur": "up", "since": 90, "pending": None, "up_secs": 500.0,
               "down_secs": 300.0, "longest": 400.0, "drops": 2, "relogins": 0, "down_kinds": [],
               "events": [{"t": 10, "type": "drop", "state": "stopped", "kind": "container", "up_secs": 10},
                          {"t": 210, "type": "recover", "kinds": ["container"], "down_secs": 200},
                          {"t": 300, "type": "drop", "state": "wechat_down", "kind": "process", "up_secs": 90},
                          {"t": 400, "type": "recover", "kinds": ["process"], "down_secs": 100}]}
        import json
        json.dump({"a": old}, open(path, "w"))
        u = U.Store(path).summary("a", 100)
        self.assertEqual((u["drops"], u["stops"]), (1, 1))
        self.assertEqual((u["down_secs"], u["off_secs"]), (100.0, 200.0))
        self.assertEqual([e["type"] for e in U.Store(path).events("a")], ["recover", "drop", "resume", "stop"])

    def test_migrates_every_account(self):
        import json
        path = os.path.join(tempfile.mkdtemp(), "u.json")
        mk = lambda: {"first": 0, "last": 9, "cur": "up", "since": 5, "pending": None, "up_secs": 5.0, "down_secs": 4.0,
                      "longest": 5.0, "drops": 1, "relogins": 0, "down_kinds": [],
                      "events": [{"t": 1, "type": "drop", "state": "stopped", "kind": "container", "up_secs": 1},
                                 {"t": 5, "type": "recover", "kinds": ["container"], "down_secs": 4}]}
        with open(path, "w") as f:
            json.dump({"a": mk(), "b": mk()}, f)
        st = U.Store(path)
        self.assertEqual([st.summary(k, 9)["stops"] for k in "ab"], [1, 1])


if __name__ == "__main__":
    unittest.main()
