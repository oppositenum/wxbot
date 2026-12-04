"""发图管线自愈的判定:只看最近一条自发媒体;失败(5)和一直发送中(1)都算卡死,历史/成功/新鲜的不算。"""
import time
import unittest
from unittest.mock import patch

from core import media_health as mh


def jam(status, age):
    with patch.object(mh, "_latest_self_media", return_value=(time.time() - age, status)):
        return mh.jammed()


class Jammed(unittest.TestCase):
    def test_failed_upload_after_grace_is_jammed(self):
        self.assertTrue(jam(5, mh.STUCK_MIN_AGE + 5))

    def test_fresh_failure_gets_a_grace_period(self):
        self.assertFalse(jam(5, 3))

    def test_stuck_pending_is_jammed_but_only_after_a_while(self):
        self.assertTrue(jam(1, mh.PENDING_MIN_AGE + 5))      # 一直「发送中」:以前不会自愈
        self.assertFalse(jam(1, 20))                          # 正常的上传中,别误判

    def test_delivered_is_never_jammed(self):
        self.assertFalse(jam(2, 9999))

    def test_old_history_is_ignored(self):
        self.assertFalse(jam(5, mh.STUCK_MAX_AGE + 60))
        self.assertFalse(jam(1, mh.STUCK_MAX_AGE + 60))

    def test_no_media_or_error_is_not_jammed(self):
        with patch.object(mh, "_latest_self_media", return_value=None):
            self.assertFalse(mh.jammed())
        with patch.object(mh, "_latest_self_media", side_effect=RuntimeError("db")):
            self.assertFalse(mh.jammed())


if __name__ == "__main__":
    unittest.main()
