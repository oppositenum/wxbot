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

    def test_stopped_container(self):
        s, _ = run(["online"] * 2 + ["stopped"] * 3)
        u = s.summary("a")
        self.assertEqual(u["by_kind"]["container"], 1)
        self.assertEqual(u["streak_secs"], 0)


if __name__ == "__main__":
    unittest.main()
